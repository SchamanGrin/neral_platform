#!/usr/bin/env python3
"""Индекс незакрытых задач — в контекст сессии с первого ответа (хук SessionStart).

Собирает карточки `tasks/<задача>/README.md` и `<компонент>/tasks/<задача>/README.md` из всех веток
репозитория (git, без переключения веток) и печатает таблицу: задача, область, ветка со свежей
карточкой, этап, статус, следующий шаг, рабочая копия в wt/.
Задача закрыта, если статус её карточки в main — «влита», «закрыта» или «остановлена»; иначе берётся карточка из ветки с самым
свежим коммитом. Сбой не блокирует старт сессии: строка «⚠» и код 0.

  python3 .agents/hooks/tasks_index.py
"""
import os
import re
import subprocess
import sys

CARD = re.compile(r'^(?:(?P<area>[^/]+)/)?tasks/(?P<task>[^/]+)/README\.md$')
CLOSED = ('влита', 'закрыта', 'остановлена')
CELL = 110
LIMIT = 10_000


def project_root():
    """Корень проекта — по расположению хука, а не по переменной среды: хук работает и из рабочей копии wt/."""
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


def scan(path):
    """Все карточки задач репозитория: корневые tasks/ и tasks/ каждого компонента."""
    branches = (git(path, 'for-each-ref', '--format=%(refname:short)', 'refs/heads') or '').split()
    cards, warn = {}, []
    for b in branches:
        dirs = [d for d in (git(path, 'ls-tree', '--name-only', '-d', b) or '').split() if not d.startswith('.')]
        paths = ['tasks'] + [f'{d}/tasks' for d in dirs]
        for p in (git(path, 'ls-tree', '-r', '--name-only', b, '--', *paths) or '').split():
            m = CARD.match(p)
            if m:
                cards.setdefault((m.group('area') or 'корневой', m.group('task'), p), []).append(b)
    wts = worktrees(path)
    rows = []
    for (area, task, card), bs in sorted(cards.items()):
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
            warn.append(f'⚠ {area}/{task} в {b}: не прочитано')
            continue
        f = card_fields(text)
        if f.get('Статус', '').lstrip('*_ ').lower().startswith(CLOSED):
            continue
        copy = next((w for br, w in wts.items() if br.endswith('/' + task)), '')
        rows.append((ts, task, area, b, f.get('Этап'), f.get('Статус'), f.get('Следующий шаг'), copy))
    return rows, warn


def main():
    try:
        root = project_root()
        try:
            rows, warn = scan(root)
        except Exception as e:  # noqa: BLE001 — индекс не должен ронять старт сессии
            rows, warn = [], [f'⚠ индекс: {e}']
        active = [r for r in rows if not (r[5] or '').lower().startswith('бэклог')]
        backlog = [r for r in rows if (r[5] or '').lower().startswith('бэклог')]
        active.sort(key=lambda r: -r[0])
        out = ['## Незакрытые задачи (индекс карточек всех веток; вход в задачу — карточка → последняя запись журнала)',
               '', '| Задача | Область | Ветка | Этап | Статус | Следующий шаг | Копия |', '| --- | --- | --- | --- | --- | --- | --- |']
        for _, task, area, b, stage, status, nxt, copy in active:
            out.append(f'| {task} | {area} | `{b}` | {short(stage)} | {short(status)} | {short(nxt)} | {copy or "—"} |')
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
