#!/usr/bin/env python3
"""Замер сессий Claude Code за период — база разбора analysis.md и сравнение «до / после» workflow-tune.

По каждой сессии, начатой в окне: ответы модели, токены (основная сессия и субагенты), пик контекста, стоимость
входа — токены до первой правки (Write/Edit, коммит, новая ветка), чтения model-log.md, ошибки тулов, вызовы sleep.
Итог: сумма, медиана стоимости входа, чтения model-log.md.

  python3 tasks/workflow-tune/sessions.py --since 2026-10-08 [--until 2026-10-11] [--project <каталог транскриптов>]
"""
import argparse
import glob
import json
import os
import re
import statistics

DEFAULT_PROJECT = os.path.expanduser('~/.claude/projects/-home-grin-project-Neral-neral-platform')
WRITE = re.compile(r'git (commit|checkout -b|switch -c)|write_text')


def usage(path):
    seen, tot, calls, peak = set(), 0, 0, 0
    for line in open(path, encoding='utf-8'):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        m = r.get('message') or {}
        if r.get('type') != 'assistant' or m.get('id') in seen or 'usage' not in m:
            continue
        seen.add(m.get('id'))
        u = m['usage']
        ctx = u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
        tot += ctx + u.get('output_tokens', 0)
        calls += 1
        peak = max(peak, ctx)
    return tot, calls, peak


def session(path):
    seen, s = set(), dict(calls=0, total=0, peak=0, first_edit=None, log_reads=0, errors=0, sleeps=0, start='')
    for line in open(path, encoding='utf-8'):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        s['start'] = s['start'] or r.get('timestamp', '')
        if r.get('type') == 'user' and isinstance((r.get('message') or {}).get('content'), list):
            s['errors'] += sum(1 for c in r['message']['content']
                               if isinstance(c, dict) and c.get('type') == 'tool_result' and c.get('is_error'))
        if r.get('type') != 'assistant':
            continue
        m = r['message']
        if m.get('id') not in seen and 'usage' in m:
            seen.add(m.get('id'))
            u = m['usage']
            ctx = u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
            s['calls'] += 1
            s['total'] += ctx + u.get('output_tokens', 0)
            s['peak'] = max(s['peak'], ctx)
        for c in m.get('content') or []:
            if c.get('type') != 'tool_use':
                continue
            inp = c.get('input') or {}
            cmd = inp.get('command', '') if c['name'] == 'Bash' else ''
            if s['first_edit'] is None and (c['name'] in ('Write', 'Edit') or WRITE.search(cmd)):
                s['first_edit'] = s['total']
            if 'model-log.md' in (cmd or inp.get('file_path', '')) and (c['name'] == 'Read' or re.search(
                    r'\b(cat|sed -n|head|tail|grep)\b', cmd)):
                s['log_reads'] += 1
            if re.search(r'\bsleep\b', cmd):
                s['sleeps'] += 1
    return s


def mln(n):
    return f'{n / 1e6:.1f}'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--since', required=True)
    ap.add_argument('--until', default='9999')
    ap.add_argument('--project', default=DEFAULT_PROJECT)
    a = ap.parse_args()
    rows = []
    for p in glob.glob(os.path.join(a.project, '*.jsonl')):
        s = session(p)
        if not s['calls'] or not (a.since <= s['start'] < a.until):
            continue
        sub = [usage(x) for x in glob.glob(os.path.join(p[:-6], 'subagents', '*.jsonl'))]
        s['sub'] = sum(t for t, _, _ in sub)
        s['id'] = os.path.basename(p)[:8]
        rows.append(s)
    rows.sort(key=lambda s: s['start'])
    print('| Сессия | Начало | Ответов | Токены, млн | Субагенты, млн | Пик, тыс. | До первой правки, млн | '
          'Чтений model-log | Ошибок тулов | sleep |')
    print('| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |')
    for s in rows:
        fe = mln(s['first_edit']) if s['first_edit'] is not None else f"{mln(s['total'])} (нет правки)"
        print(f"| {s['id']} | {s['start'][:16]} | {s['calls']} | {mln(s['total'])} | {mln(s['sub'])} | "
              f"{s['peak'] // 1000} | {fe} | {s['log_reads']} | {s['errors']} | {s['sleeps']} |")
    entry = [s['first_edit'] if s['first_edit'] is not None else s['total'] for s in rows]
    if rows:
        print(f"\nСессий: {len(rows)}; токены: {mln(sum(s['total'] for s in rows))} млн + субагенты "
              f"{mln(sum(s['sub'] for s in rows))} млн; вход (до первой правки): сумма {mln(sum(entry))} млн, "
              f"медиана {mln(statistics.median(entry))} млн; чтений model-log.md: {sum(s['log_reads'] for s in rows)} "
              f"в {sum(1 for s in rows if s['log_reads'])} сессиях; sleep: {sum(s['sleeps'] for s in rows)}")


if __name__ == '__main__':
    main()
