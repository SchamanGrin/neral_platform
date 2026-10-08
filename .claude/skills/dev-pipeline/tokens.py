#!/usr/bin/env python3
"""Токены вызовов моделей по транскриптам — строки для tasks/<задача>/model-log.md.

Claude Code: основная сессия и каждый её субагент — отдельной строкой; окно этапа задаётся --since / --until (UTC,
как в транскрипте). Codex: строка на каждую итерацию (task_complete) — разность накопительных итогов.

  python3 .claude/skills/dev-pipeline/tokens.py claude <id сессии> [--since 2026-10-07T12:00] [--until ...]
  python3 .claude/skills/dev-pipeline/tokens.py codex <id сессии>

Колонки вывода совпадают с таблицей «Вызовы» лога: Вход | Кэш: чтение | Кэш: запись | Выход | Рассуждения | Всего.
В примечании — число ответов модели и пик контекста: пик выше 250 тыс. — признак, что этап не сбросил сессию.
"""
import argparse
import glob
import json
import os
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


def cmd_claude(a):
    found = glob.glob(os.path.join(CLAUDE_DIR, '*', a.session + '.jsonl'))
    if not found:
        sys.exit(f'транскрипт {a.session} не найден в {CLAUDE_DIR}')
    path = found[0]
    s = claude_usage(path, a.since, a.until)
    print(row(s['first'][:10], 'Claude Code, основная сессия', s['model'], a.session, s, peak_note(s)))
    for sub in sorted(glob.glob(os.path.join(path[:-6], 'subagents', 'agent-*.jsonl'))):
        s = claude_usage(sub, a.since, a.until)
        if not s['calls']:
            continue
        meta_path = sub[:-6] + '.meta.json'
        meta = json.load(open(meta_path, encoding='utf-8')) if os.path.exists(meta_path) else {}
        desc = (meta.get('description') or meta.get('agentType') or '').replace('|', '/')[:60]
        kind = 'субагент (fork скилла)' if os.path.exists(sub[:-6] + '.forked-skill.json') else 'субагент'
        sid = os.path.basename(sub)[len('agent-'):-6]
        print(row(s['first'][:10], f'{kind}: {desc}', s['model'], sid, s, peak_note(s)))


def cmd_codex(a):
    found = glob.glob(os.path.join(CODEX_DIR, '**', f'*{a.session}*.jsonl'), recursive=True)
    if not found:
        sys.exit(f'сессия Codex {a.session} не найдена в {CODEX_DIR}')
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
            print(row(r['timestamp'][:10], f'Codex, итерация {it}', model or 'н/д', a.session, s,
                      'вход без кэша = input − cached; разность накопительных итогов'))
            prev = {k: last.get(k, 0) for k in prev}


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
    a = ap.parse_args()
    a.fn(a)


if __name__ == '__main__':
    main()
