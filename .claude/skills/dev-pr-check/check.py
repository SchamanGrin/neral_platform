#!/usr/bin/env python3
"""Проверка ветки перед PR и вливом в main: из неё не уходит лишнее (спека — tasks/git-guard/spec.md).

    check.py --repo <каталог> [--branch <ветка>] [--base <ссылка>] [--no-fetch]

Проверяется только неотправленное: rev-list <ветка> --not <база> --remotes=origin, каждый коммит по отдельности.
Вердикт: ЧИСТО (0), ПОДТВЕРДИТЬ (1), БЛОК (2); ошибка запуска — 3. Значения в выводе замаскированы — не больше 4 первых символов.
Только стандартная библиотека.
"""
import argparse
import fnmatch
import hashlib
import ipaddress
import math
import os
import re
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
WORKSPACE = SKILL_DIR.parents[2]  # .claude/skills/dev-pr-check → корень рабочего каталога

BLOCK, CONFIRM = 'БЛОК', 'ПОДТВЕРДИТЬ'
MAX_BLOB = 500 * 1024
MIN_VALUE = 8

# П2: запрещённые файлы — по имени файла
FORBIDDEN = ['.env', '.env.*', 'inventory.env', '*.db', '*.sqlite', '*.sqlite3', '*.dump', '*.sql.gz', '*.log',
             '*.pem', '*.key', '*.p12', '*.pfx', 'id_rsa*', 'id_ed25519*', 'id_ecdsa*',
             '*.zip', '*.tar', '*.tar.*', '*.tgz', '*.7z', '*.rar', '*.whl']
FORBIDDEN_OK = ['*.example']

# П5: шаблоны ключей (research.md, Q3)
KEY_PATTERNS = [
    ('OpenRouter', r'sk-or-v1-[0-9a-f]{64}'),
    ('Anthropic', r'sk-ant-(?:api03|admin01)-[A-Za-z0-9_\-]{80,}AA'),
    ('OpenAI', r'sk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}'),
    ('OpenAI', r'sk-[A-Za-z0-9_\-]{20,}T3BlbkFJ[A-Za-z0-9_\-]{20,}'),
    ('GitHub', r'\bgh[pousr]_[A-Za-z0-9]{36}\b'),
    ('GitHub', r'\bgithub_pat_[A-Za-z0-9_]{82}\b'),
    ('AWS', r'\b(?:AKIA|ASIA|ABIA|ACCA|A3T[A-Z0-9])[A-Z2-7]{16}\b'),
    ('приватный ключ PEM', r'-----BEGIN[ A-Z0-9]*PRIVATE KEY-----'),
    ('Yandex Cloud IAM', r'\bt1\.[A-Za-z0-9_\-]+={0,2}\.[A-Za-z0-9_\-]{86}={0,2}'),
    ('Yandex Cloud API-ключ', r'\bAQVN[A-Za-z0-9_\-]{35,38}\b'),
    ('Yandex Cloud статический ключ', r'\bYC[A-Za-z0-9_\-]{38}\b'),
    ('Yandex OAuth', r'\by[0-6]_[-_A-Za-z0-9]{55,199}\b'),
    ('Yandex Cloud cookie', r'\byccs__[0-9a-f]{64}_[0-9a-f]{8}\b'),
]
KEY_RES = [(n, re.compile(p)) for n, p in KEY_PATTERNS]

# П6: похоже на секрет — имя переменной + значение с высокой энтропией
SECRETISH = re.compile(r'(?i)[\w.\-]*(?:key|secret|token|passw(?:or)?d)[\w.\-]*["\']?\s*[:=]\s*["\']?'
                       r'([A-Za-z0-9+/=_\-.]{16,})')
ENTROPY = 3.5

# П7: данные окружения по форме
IPV4 = re.compile(r'(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?!\d|\.\d)')
CLOUD_ID = re.compile(r'\b(?:b1g|bpf)[a-z0-9]{17}\b')

# П6–П7 не проверяются в этих путях (как глобальный allowlist gitleaks)
HEURISTIC_SKIP = ['*.png', '*.jpg', '*.jpeg', '*.gif', '*.svg', '*.ico', '*.webp', '*.woff', '*.woff2', '*.ttf',
                  '*.otf', '*.eot', '*.lock', 'package-lock.json', 'go.sum', '*.min.js', '*.min.css']
HEURISTIC_SKIP_DIRS = ['node_modules', 'vendor']

# П4: источники значений
SECRET_NAME = re.compile(r'PASSWORD|TOKEN|KEY|SECRET')               # .env* → БЛОК
ENV_DATA_NAME = re.compile(r'_IP\b|_IP_|_ID\b|_ID_|BUCKET|PROFILE')  # .env* → ПОДТВЕРДИТЬ
INVENTORY_SKIP_NAME = re.compile(r'USER|DOMAIN|PORT')
WALK_PRUNE = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', 'vendor', 'dist', 'build', '.pytest_cache'}


def fail(msg):
    print(f'dev-pr-check: {msg}', file=sys.stderr)
    sys.exit(3)


def git(repo, *args, check=True):
    r = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, errors='replace')
    if check and r.returncode != 0:
        fail(f'git {" ".join(args)}: {r.stderr.strip()}')
    return r.stdout


def mask(value):
    return value[:4] + '…' if len(value) > 4 else '…'


def fingerprint(value):
    return 'sha256:' + hashlib.sha256(value.encode()).hexdigest()


def entropy(s):
    return -sum(c / len(s) * math.log2(c / len(s)) for c in (s.count(ch) for ch in set(s)))


def name_matches(path, patterns):
    base = path.rsplit('/', 1)[-1]
    return any(fnmatch.fnmatch(base, p) or fnmatch.fnmatch(path, p) for p in patterns)


def parse_env(path):
    out = []
    try:
        text = Path(path).read_text(errors='replace')
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        name, value = line.split('=', 1)
        name = name.removeprefix('export ').strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        out.append((name, value))
    return out


def env_values(workspace):
    """П4: значения из локальных .env* и inventory.env рабочего каталога → {значение: (источник, уровень)}."""
    secrets, examples = {}, set()
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in WALK_PRUNE]
        for fn in filenames:
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, workspace)
            if fn.endswith('.example'):
                examples.update(v for _, v in parse_env(path))
            elif fn == 'inventory.env':
                for name, v in parse_env(path):
                    skip = INVENTORY_SKIP_NAME.search(name) or (name.endswith('_DIR') and 'KEY' not in name)
                    if not skip:
                        secrets.setdefault(v, (f'{rel}:{name}', BLOCK))
            elif fn == '.env' or fn.startswith('.env.'):
                for name, v in parse_env(path):
                    if SECRET_NAME.search(name):
                        secrets[v] = (f'{rel}:{name}', BLOCK)
                    elif ENV_DATA_NAME.search(name):
                        secrets.setdefault(v, (f'{rel}:{name}', CONFIRM))
    return {v: src for v, src in secrets.items() if len(v) >= MIN_VALUE and v not in examples}


def load_allow(path, repo_name):
    """Строки allow.txt: <репозиторий> <проверка> <путь-шаблон | sha256:…> # причина."""
    rules = []
    if path.exists():
        for line in path.read_text().splitlines():
            parts = line.split('#', 1)[0].split()
            if len(parts) >= 3 and parts[0] in (repo_name, '*'):
                rules.append((parts[1], parts[2]))
    return rules


class Report:
    def __init__(self, allow):
        self.allow, self.items, self.allowed = allow, [], 0

    def add(self, level, check, text, path=None, value=None):
        for chk, pat in self.allow:
            if chk != check:
                continue
            if pat.startswith('sha256:') and value is not None and fingerprint(value) == pat:
                self.allowed += 1
                return
            if not pat.startswith('sha256:') and path is not None and fnmatch.fnmatch(path, pat):
                self.allowed += 1
                return
        item = (level, check, text)
        if item not in self.items:
            self.items.append(item)


def commit_range(repo, branch, base):
    args = ['rev-list', branch, '--not', base]
    if git(repo, 'remote', check=False).split():
        args.append('--remotes=origin')
    return args[1:]


def check_commits(repo, rng, task, base, rep):
    """П1: чужие коммиты."""
    log = git(repo, 'log', '--format=%H%x00%P%x00%s', *rng)
    for line in log.splitlines():
        sha, parents, subject = line.split('\x00', 2)
        own = task and task in subject
        merge_ok = len(parents.split()) > 1 and ('main' in subject.split() or "'main'" in subject)
        if not (own or merge_ok):
            rep.add(CONFIRM, 'П1', f'чужой коммит {sha[:9]} «{subject[:80]}»')
    if git(repo, 'rev-parse', '-q', '--verify', 'origin/main', check=False).strip():
        ahead = set(git(repo, 'rev-list', 'origin/main..main').split())
        inrange = ahead & set(git(repo, 'rev-list', *rng).split())
        if inrange:
            rep.add(CONFIRM, 'П1', f'локальный main впереди origin/main: {len(inrange)} его коммит(ов) уйдут с веткой')


def check_files(repo, rng, rep):
    """П2: запрещённые файлы, П3: крупные блобы."""
    log = git(repo, 'log', '--format=\x01%H', '--name-only', '--diff-filter=AMRC', '--no-renames', *rng)
    sha = ''
    for line in log.splitlines():
        if line.startswith('\x01'):
            sha = line[1:]
        elif line and name_matches(line, FORBIDDEN) and not name_matches(line, FORBIDDEN_OK):
            rep.add(BLOCK, 'П2', f'запрещённый файл {line} (коммит {sha[:9]})', path=line)
    objs = git(repo, 'rev-list', '--objects', *rng)
    if not objs.strip():
        return
    r = subprocess.run(['git', '-C', str(repo), 'cat-file',
                        '--batch-check=%(objecttype) %(objectname) %(objectsize) %(rest)'],
                       input=objs, capture_output=True, text=True, errors='replace')
    for line in r.stdout.splitlines():
        kind, _, size, *rest = line.split(' ', 3)
        if kind == 'blob' and int(size) > MAX_BLOB:
            path = rest[0] if rest else '?'
            rep.add(BLOCK, 'П3', f'файл {path}: {int(size) / 1024 / 1024:.1f} МБ > 500 КБ', path=path)


def added_lines(repo, rng):
    """Добавленные строки каждого коммита: (sha, путь, номер строки, текст). Слияния — только свои строки (--cc)."""
    p = subprocess.Popen(['git', '-C', str(repo), 'log', '-p', '--cc', '-U0', '--no-color', '--no-ext-diff',
                          '--format=\x01%H', *rng], stdout=subprocess.PIPE, text=True, errors='replace')
    sha = path = None
    ncols, lineno = 1, 0
    for raw in p.stdout:
        line = raw.rstrip('\n')
        if line.startswith('\x01'):
            sha, path = line[1:], None
        elif line.startswith('+++ '):
            path = line[6:] if line.startswith('+++ b/') else None
        elif line.startswith('@@'):
            at = len(line) - len(line.lstrip('@'))
            ncols = at - 1
            m = re.search(r'\+(\d+)', line.split(' ' + '@' * at, 1)[0])
            lineno = int(m.group(1)) if m else 0
        elif path and sha and (line.startswith('+') or line.startswith(' ') or line.startswith('-')):
            prefix, text = line[:ncols], line[ncols:]
            if '-' in prefix:
                continue
            if prefix == '+' * ncols:
                yield sha, path, lineno, text
            lineno += 1
    p.wait()


def check_content(repo, rng, values, rep):
    """П4–П7 по добавленным строкам."""
    for sha, path, n, text in added_lines(repo, rng):
        where = f'{path}:{n} (коммит {sha[:9]})'
        hit = False
        for v, (src, level) in values.items():
            if v in text:
                hit = True
                rep.add(level, 'П4', f'значение {src.rsplit(":", 1)[-1]} из {src.rsplit(":", 1)[0]} '
                                     f'«{mask(v)}» в {where}', path=path, value=v)
        for name, rx in KEY_RES:
            for m in rx.finditer(text):
                hit = True
                rep.add(BLOCK, 'П5', f'ключ {name} «{mask(m.group(0))}» в {where}', path=path, value=m.group(0))
        if hit or name_matches(path, HEURISTIC_SKIP) or any(d in path.split('/') for d in HEURISTIC_SKIP_DIRS):
            continue
        for m in SECRETISH.finditer(text):
            v = m.group(1)
            if re.search(r'\d', v) and re.search(r'[A-Za-z]', v) and entropy(v) > ENTROPY:
                rep.add(CONFIRM, 'П6', f'похоже на секрет «{mask(v)}» в {where}', path=path, value=v)
        for m in IPV4.finditer(text):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            if ip.is_global:
                rep.add(CONFIRM, 'П7', f'публичный IP «{mask(m.group(1))}» в {where}', path=path, value=m.group(1))
        for m in CLOUD_ID.finditer(text):
            rep.add(CONFIRM, 'П7', f'похоже на id облака «{mask(m.group(0))}» в {where}', path=path,
                    value=m.group(0))


def main():
    ap = argparse.ArgumentParser(description='dev-pr-check: из ветки не уходит лишнее')
    ap.add_argument('--repo', default='.')
    ap.add_argument('--branch', help='по умолчанию — текущая')
    ap.add_argument('--base', help='по умолчанию origin/main, без удалённого — main')
    ap.add_argument('--task', help='по умолчанию — из имени ветки <тип>/<задача>[-n]')
    ap.add_argument('--workspace', default=str(WORKSPACE), help='где искать .env* и inventory.env')
    ap.add_argument('--allow', default=str(SKILL_DIR / 'allow.txt'))
    ap.add_argument('--no-fetch', action='store_true')
    a = ap.parse_args()

    repo = Path(git(a.repo, 'rev-parse', '--show-toplevel').strip())
    ws = Path(a.workspace).resolve()
    repo_name = 'root' if repo == ws else (os.path.relpath(repo, ws) if repo.is_relative_to(ws) else repo.name)
    branch = a.branch or git(repo, 'symbolic-ref', '--short', 'HEAD').strip()
    if not git(repo, 'rev-parse', '-q', '--verify', branch, check=False).strip():
        fail(f'в {repo_name} нет ветки {branch}')
    has_remote = bool(git(repo, 'remote', check=False).split())
    notes = []
    if has_remote and not a.no_fetch:
        r = subprocess.run(['git', '-C', str(repo), 'fetch', '-q', 'origin'], capture_output=True, text=True,
                           timeout=120)
        if r.returncode:
            notes.append('git fetch не удался — проверка по последним известным ссылкам origin')
    base = a.base or ('origin/main' if has_remote and git(repo, 'rev-parse', '-q', '--verify', 'origin/main',
                                                          check=False).strip() else 'main')
    m = re.match(r'^[a-z]+/(.+?)(?:-\d+)?$', branch)
    task = a.task or (m.group(1) if m else '')

    rng = commit_range(repo, branch, base)
    commits = git(repo, 'rev-list', *rng).split()
    rep = Report(load_allow(Path(a.allow), repo_name))
    if commits:
        check_commits(repo, rng, task, base, rep)
        check_files(repo, rng, rep)
        check_content(repo, rng, env_values(ws), rep)

    print(f'dev-pr-check: {repo_name}, ветка {branch} ({git(repo, "rev-parse", branch).strip()}), база {base}, '
          f'задача {task or "—"}; неотправленных коммитов: {len(commits)}')
    for n in notes:
        print(f'  внимание: {n}')
    for level in (BLOCK, CONFIRM):
        for lv, chk, text in rep.items:
            if lv == level:
                print(f'  {lv} {chk} {text}')
    if rep.allowed:
        print(f'  снято списком разрешённого: {rep.allowed}')
    levels = {lv for lv, _, _ in rep.items}
    verdict = BLOCK if BLOCK in levels else CONFIRM if CONFIRM in levels else 'ЧИСТО'
    print(f'Вердикт: {verdict}')
    return {'ЧИСТО': 0, CONFIRM: 1, BLOCK: 2}[verdict]


if __name__ == '__main__':
    sys.exit(main())
