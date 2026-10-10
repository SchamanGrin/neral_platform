#!/usr/bin/env python3
"""Токены вызовов моделей по транскриптам — строки для tasks/<задача>/model-log.md.

Claude Code: основная сессия и каждый её субагент — отдельной строкой; окно этапа задаётся --since / --until (UTC,
как в транскрипте). Codex: строка на каждую итерацию (task_complete) — разность накопительных итогов.

  python3 .claude/skills/dev-pipeline/tokens.py claude <id сессии> [--since 2026-10-07T12:00] [--until ...]
  python3 .claude/skills/dev-pipeline/tokens.py codex <id сессии>
  python3 .claude/skills/dev-pipeline/tokens.py log <задача> <этап> [<id сессии>…] [--codex <id>…] [--since/--until]

`log` — запись конца этапа одной командой: дописывает строки в tasks/<задача>/model-log.md текущей рабочей копии,
пересчитывает «Итого» и «Токены всего» карточки. Сессия по умолчанию — ${CLAUDE_SESSION_ID} со всеми субагентами.
Ключ строки — id сессии + этап: повторный запуск обновляет числа своих строк, не дублирует; остальные строки и
ручные примечания не трогает.

Колонки вывода совпадают с таблицей «Вызовы» лога: Вход | Кэш: чтение | Кэш: запись | Выход | Рассуждения | Всего.
В примечании — число ответов модели и пик контекста: пик выше 250 тыс. — признак, что этап не сбросил сессию.
"""
import argparse
import collections
import glob
import json
import os
import re
import subprocess
import sys

CLAUDE_DIR = os.path.expanduser('~/.claude/projects')
CODEX_DIR = os.path.expanduser('~/.codex/sessions')
PEAK_WARN = 250_000


def fmt(n):
    return f'{n:,}'.replace(',', ' ') if isinstance(n, int) else n


def in_window(ts, since, until):
    return (not since or ts >= since) and (not until or ts < until)


def claude_usage(path, since, until):
    """Сумма usage по уникальным ответам модели (один ответ пишется в транскрипт несколькими записями)."""
    seen, s = set(), dict(calls=0, inp=0, read=0, write=0, out=0, think=0, peak=0, model='', first='', last='')
    for line in open(path, encoding='utf-8'):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get('type') != 'assistant' or not in_window(r.get('timestamp', ''), since, until):
            continue
        m = r['message']
        if m.get('id') in seen or 'usage' not in m:
            continue
        seen.add(m.get('id'))
        u = m['usage']
        ctx = u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
        s['calls'] += 1
        s['inp'] += u.get('input_tokens', 0)
        s['read'] += u.get('cache_read_input_tokens', 0)
        s['write'] += u.get('cache_creation_input_tokens', 0)
        s['out'] += u.get('output_tokens', 0)
        s['think'] += (u.get('output_tokens_details') or {}).get('thinking_tokens', 0)
        s['peak'] = max(s['peak'], ctx)
        s['model'] = s['model'] or m.get('model', '')
        s['first'] = s['first'] or r['timestamp']
        s['last'] = r['timestamp']
    s['total'] = s['inp'] + s['read'] + s['write'] + s['out']
    return s


def row(date, kind, model, sid, s, note):
    think = fmt(s['think']) if s['think'] else '—'
    cells = [date, '<этап>', kind, model, sid, fmt(s['inp']), fmt(s['read']), fmt(s['write']), fmt(s['out']), think,
             fmt(s['total']), note]
    return '| ' + ' | '.join(cells) + ' |'


def peak_note(s):
    note = f"{s['calls']} ответов, пик контекста {s['peak'] // 1000} тыс."
    return note + ' — **выше порога, сессия не сброшена**' if s['peak'] > PEAK_WARN else note


def claude_rows(session, since, until):
    found = glob.glob(os.path.join(CLAUDE_DIR, '*', session + '.jsonl'))
    if not found:
        raise LookupError(f'транскрипт {session} не найден в {CLAUDE_DIR}')
    path = found[0]
    s = claude_usage(path, since, until)
    yield s['first'][:10], 'Claude Code, основная сессия', s['model'], session, s, peak_note(s)
    for sub in sorted(glob.glob(os.path.join(path[:-6], 'subagents', 'agent-*.jsonl'))):
        s = claude_usage(sub, a.since, a.until)
        if not s['calls']:
            continue
        meta_path = sub[:-6] + '.meta.json'
        meta = json.load(open(meta_path, encoding='utf-8')) if os.path.exists(meta_path) else {}
        desc = (meta.get('description') or meta.get('agentType') or '').replace('|', '/')[:60]
        kind = 'субагент (fork скилла)' if os.path.exists(sub[:-6] + '.forked-skill.json') else 'субагент'
        sid = os.path.basename(sub)[len('agent-'):-6]
        yield s['first'][:10], f'{kind}: {desc}', s['model'], sid, s, peak_note(s)


def cmd_claude(a):
    try:
        for r in claude_rows(a.session, a.since, a.until):
            print(row(*r))
    except LookupError as e:
        sys.exit(str(e))


def codex_rows(session):
    found = glob.glob(os.path.join(CODEX_DIR, '**', f'*{session}*.jsonl'), recursive=True)
    if not found:
        raise LookupError(f'сессия Codex {session} не найдена в {CODEX_DIR}')
    prev = dict(input_tokens=0, cached_input_tokens=0, output_tokens=0, reasoning_output_tokens=0)
    last, model, it = None, '', 0
    for line in open(found[0], encoding='utf-8'):
        r = json.loads(line)
        p = r.get('payload') or {}
        model = p.get('model') or model
        if p.get('type') == 'token_count' and p.get('info'):
            last = p['info']['total_token_usage']
        if p.get('type') == 'task_complete' and last:
            it += 1
            d = {k: last.get(k, 0) - prev[k] for k in prev}
            s = dict(inp=d['input_tokens'] - d['cached_input_tokens'], read=d['cached_input_tokens'], write=0,
                     out=d['output_tokens'], think=d['reasoning_output_tokens'])
            s['total'] = s['inp'] + s['read'] + s['out']
            yield (r['timestamp'][:10], f'Codex, итерация {it}', model or 'н/д', f'{session}#{it}', s,
                   'вход без кэша = input − cached; разность накопительных итогов')
            prev = {k: last.get(k, 0) for k in prev}


def cmd_codex(a):
    try:
        for r in codex_rows(a.session):
            print(row(*r))
    except LookupError as e:
        sys.exit(str(e))


def cells(line):
    return [c.strip() for c in line.strip().strip('|').split('|')]


def num(c):
    c = c.replace(' ', '').replace('\u00a0', '')
    return int(c) if c.isdigit() else 0


def task_dir(task):
    top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True).stdout.strip()
    for base in (top, os.getcwd()):
        d = os.path.join(base, 'tasks', task)
        if base and os.path.exists(os.path.join(d, 'model-log.md')):
            return d
    return None


def totals_table(calls):
    by = collections.OrderedDict()
    for c in calls:
        t = by.setdefault(c[3], [0] * 7)
        t[0] += 1
        for i in range(6):
            t[i + 1] += num(c[5 + i])
    lines = ['| Модель | Вызовов | Вход | Кэш: чтение | Кэш: запись | Выход | В т. ч. рассуждения | Всего |',
             '| --- | --- | --- | --- | --- | --- | --- | --- |']
    grand = [0] * 7
    for model, t in by.items():
        lines.append('| ' + ' | '.join([model] + [fmt(v) for v in t]) + ' |')
        grand = [g + v for g, v in zip(grand, t)]
    lines.append('| **Всего** | ' + ' | '.join(fmt(v) for v in grand) + ' |')
    return lines, grand[6]


def cmd_log(a):
    d = task_dir(a.task)
    if not d:
        sys.exit(f'нет tasks/{a.task}/model-log.md в текущей рабочей копии')
    sessions = a.sessions or [os.environ.get('CLAUDE_SESSION_ID', '')]
    if not any(sessions) and not a.codex:
        sys.exit('id сессии не задан и нет ${CLAUDE_SESSION_ID}')
    new = []
    for sid in filter(None, sessions):
        try:
            new += [r for r in claude_rows(sid, a.since, a.until) if r[4]['calls']]
        except LookupError as e:
            new.append((a.since[:10] or 'н/д', 'Claude Code', 'н/д', sid, None, f'н/д: {e}'))
    for sid in a.codex:
        try:
            new += list(codex_rows(sid))
        except LookupError as e:
            new.append(('н/д', 'Codex', 'н/д', sid, None, f'н/д: {e}'))
    path = os.path.join(d, 'model-log.md')
    text = open(path, encoding='utf-8').read()
    lines = text.split('\n')
    head = next(i for i, l in enumerate(lines) if l.startswith('| Дата |'))
    end = head + 2
    while end < len(lines) and lines[end].startswith('|'):
        end += 1
    calls = lines[head + 2:end]
    index = {(cells(l)[4], cells(l)[1]): i for i, l in enumerate(calls)}
    added = updated = 0
    for date, kind, model, sid, s, note in new:
        if s is None:
            line = '| ' + ' | '.join([date, a.stage, kind, model, sid] + ['н/д'] * 6 + [note]) + ' |'
        else:
            line = row(date, kind, model, sid, s, note).replace('<этап>', a.stage, 1)
        key = (sid, a.stage)
        if key in index:
            old = cells(calls[index[key]])
            fresh = cells(line)
            merged = old[:5] + fresh[5:11] + old[11:]  # числа — свои, тип и примечание могли править руками
            merged_line = '| ' + ' | '.join(merged) + ' |'
            if merged_line != calls[index[key]]:
                calls[index[key]] = merged_line
                updated += 1
        else:
            index[key] = len(calls)
            calls.append(line)
            added += 1
    lines[head + 2:end] = calls
    total_head = next(i for i, l in enumerate(lines) if l.startswith('| Модель |'))
    total_end = total_head
    while total_end < len(lines) and lines[total_end].startswith('|'):
        total_end += 1
    table, grand = totals_table([cells(l) for l in calls])
    lines[total_head:total_end] = table
    out = '\n'.join(lines)
    if out != text:
        open(path, 'w', encoding='utf-8').write(out)
    card = os.path.join(d, 'README.md')
    if os.path.exists(card):
        c = open(card, encoding='utf-8').read()
        c2 = re.sub(r'^\| Токены всего \|.*\|$', f'| Токены всего | {fmt(grand)} (см. `model-log.md`) |', c, flags=re.M)
        if c2 != c:
            open(card, 'w', encoding='utf-8').write(c2)
    print(f'+{added} строк, обновлено {updated}, всего {len(calls)}; токены задачи {fmt(grand)}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest='cmd', required=True)
    c = sp.add_parser('claude')
    c.add_argument('session')
    c.add_argument('--since', default='')
    c.add_argument('--until', default='')
    c.set_defaults(fn=cmd_claude)
    x = sp.add_parser('codex')
    x.add_argument('session')
    x.set_defaults(fn=cmd_codex)
    g = sp.add_parser('log')
    g.add_argument('task')
    g.add_argument('stage')
    g.add_argument('sessions', nargs='*')
    g.add_argument('--codex', nargs='*', default=[])
    g.add_argument('--since', default='')
    g.add_argument('--until', default='')
    g.set_defaults(fn=cmd_log)
    a = ap.parse_args()
    a.fn(a)


if __name__ == '__main__':
    main()
