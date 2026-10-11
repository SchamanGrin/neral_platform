#!/usr/bin/env python3
"""Индекс незакрытых задач — в контекст сессии с первого ответа (хук SessionStart).

Собирает карточки tasks/*/README.md из всех веток шести репозиториев (git, без переключения веток) и печатает
таблицу: задача, ведущий репозиторий, ветка со свежей карточкой, этап, статус, следующий шаг, рабочая копия в wt/.
Задача закрыта, если статус её карточки в main — «влита», «закрыта» или «остановлена»; иначе берётся карточка из ветки с самым
свежим коммитом. Сбой не блокирует старт сессии: строка «⚠» и код 0.

  python3 .claude/hooks/tasks_index.py
"""
import os
import subprocess
import sys

REPOS = ['.', 'demo', 'reports', 'reports-llm', 'e2e', 'devops']
CLOSED = ('влита', 'закрыта', 'остановлена')
CELL = 110
LIMIT = 10_000


def project_root():
    """Корень проекта — по расположению хука, а не по CLAUDE_PROJECT_DIR: хук работает и из рабочей копии wt/."""
    here = os.path.dirname(os.path.abspath(__file__))
    common = git(here, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    return os.path.dirname(common.strip()) if common else os.path.dirname(os.path.dirname(here))


def git(repo, *args):
    r = subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, timeout=5)
    return r.stdout if r.returncode == 0 else None


def card_fields(text):
    f = {}
    for line in text.splitlines():
        if line.startswith('## '):
            break
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) >= 2 and cells[0] in ('Этап', 'Статус', 'Следующий шаг'):
            f[cells[0]] = '|'.join(cells[1:]).strip()
    return f


def short(s):
    s = (s or '—').replace('|', '/')
    return s if len(s) <= CELL else s[:CELL - 1] + '…'


def worktrees(repo):
    """ветка → путь рабочей копии в wt/ (относительно корня проекта)."""
    out, cur = {}, None
    for line in (git(repo, 'worktree', 'list', '--porcelain') or '').splitlines():
        if line.startswith('worktree '):
            cur = line[9:]
        elif line.startswith('branch ') and cur and '/wt/' in cur + '/':
            out[line[len('branch refs/heads/'):]] = 'wt/' + cur.split('/wt/', 1)[1]
    return out


def scan(root, repo):
    path = os.path.join(root, repo)
    name = 'корневой' if repo == '.' else repo
    if not os.path.isdir(path):
        return [], [f'⚠ {name}: нет каталога']
    branches = (git(path, 'for-each-ref', '--format=%(refname:short)', 'refs/heads') or '').split()
    cards, warn = {}, []
    for b in branches:
        for p in (git(path, 'ls-tree', '--name-only', b, 'tasks/') or '').split():
            cards.setdefault(p.split('/', 1)[1], []).append(b)
    wts = worktrees(path)
    rows = []
    for task, bs in sorted(cards.items()):
        card = f'tasks/{task}/README.md'
        if 'main' in bs:
            main = card_fields(git(path, 'show', f'main:{card}') or '')
            if main.get('Статус', '').lstrip('*_ ').lower().startswith(CLOSED):
                continue
        dated = []
        for b in bs:
            ts = git(path, 'log', '-1', '--format=%ct', b, '--', card)
            if ts and ts.strip():
                dated.append((int(ts), b))
        if not dated:
            continue
        ts, b = max(dated)
        text = git(path, 'show', f'{b}:{card}')
        if text is None:
            warn.append(f'⚠ {name}/{b}: не прочитано')
            continue
        f = card_fields(text)
        if f.get('Статус', '').lstrip('*_ ').lower().startswith(CLOSED):
            continue
        copy = next((w for br, w in wts.items() if br.endswith('/' + task)), '')
        rows.append((ts, task, name, b, f.get('Этап'), f.get('Статус'), f.get('Следующий шаг'), copy))
    return rows, warn


def main():
    try:
        root = project_root()
        rows, warn = [], []
        for repo in REPOS:
            try:
                r, w = scan(root, repo)
            except Exception as e:  # noqa: BLE001 — индекс не должен ронять старт сессии
                r, w = [], [f'⚠ {repo}: {e}']
            rows += r
            warn += w
        active = [r for r in rows if not (r[5] or '').lower().startswith('бэклог')]
        backlog = [r for r in rows if (r[5] or '').lower().startswith('бэклог')]
        active.sort(key=lambda r: -r[0])
        out = ['## Незакрытые задачи (индекс карточек всех веток; вход в задачу — карточка → последняя запись журнала)',
               '', '| Задача | Репо | Ветка | Этап | Статус | Следующий шаг | Копия |', '| --- | --- | --- | --- | --- | --- | --- |']
        for _, task, repo, b, stage, status, nxt, copy in active:
            out.append(f'| {task} | {repo} | `{b}` | {short(stage)} | {short(status)} | {short(nxt)} | {copy or "—"} |')
        if backlog:
            out.append('')
            out.append('Бэклог: ' + ', '.join(f'{r[1]} ({r[2]})' for r in backlog))
        out += warn
        text = '\n'.join(out)
        print(text if len(text) <= LIMIT else text[:LIMIT - 20] + '\n… (обрезано)')
    except Exception as e:  # noqa: BLE001
        print(f'⚠ индекс задач не собран: {e}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
