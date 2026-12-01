#!/usr/bin/env python3
"""Значения из .env не попадают в вывод и контекст модели (хук PreToolUse на Bash).

Отклоняет: подгрузку .env* в оболочку (`source`, `.`, `set -a` вместе с .env*) и печать файла (`cat`, `head`,
`tail`, `less`, `grep` без `-c`/`-l`/`-q` …). Пропускает: имена ключей без значений (`sed 's/=.*//' .env`,
`grep -c '^KEY=' .env`), `--env-file`, шаблоны `.env.example` / `.sample` / `.template`.
Ошибка разбора входа — пропуск (fail-open) с сообщением в stderr: запрет `Read(**/.env)` в настройках остаётся.

  echo '{"tool_input":{"command":"source .env"}}' | python3 .agents/hooks/guard_env.py
"""
import json
import os
import re
import shlex
import sys

TEMPLATES = ('example', 'sample', 'template', 'dist')
PRINTERS = {'cat', 'head', 'tail', 'less', 'more', 'bat', 'batcat', 'tac', 'nl', 'xxd', 'od', 'strings', 'view'}
GREPS = {'grep', 'egrep', 'fgrep', 'rg', 'ag'}
SAFE_GREP = re.compile(r'^-(?:[a-zA-Z]*[clLq][a-zA-Z]*|-count|-files-with(?:out)?-match(?:es)?|-quiet|-silent)$')
WRAPPERS = {'sudo', 'env', 'command', 'builtin', 'exec', 'nohup', 'time'}
SEP = re.compile(r'\$\(|<\(|`|\)|&&|\|\||[;|&\n]')

REASON = ('Команда вывела бы значения из {f} в контекст модели — запрещено (AGENTS.md, «Безопасность и расходы»). '
          'Значения передавай процессу без эха: `docker compose --env-file <файл> …` или '
          '`sed \'/^#/d;/^$/d\' <файл> | xargs -d \'\\n\' env <команда>` — значения уходят дочернему процессу; '
          'имена ключей без значений — `sed \'s/=.*//\' <файл>`, наличие ключа — `grep -c \'^KEY=\' <файл>`.')


def is_env(tok):
    name = os.path.basename(tok.strip('\'"'))
    m = re.fullmatch(r'(?:.+)?\.env(?:\.(.+))?', name)
    return bool(m) and not (m.group(1) or '').lower().startswith(TEMPLATES)


def words(segment):
    try:
        return shlex.split(segment, comments=True)
    except ValueError:
        return segment.split()


def verdict(command):
    """Имя файла .env, если команда выводит его значения, иначе None."""
    segments = [words(s) for s in SEP.split(command)]
    env_anywhere = [t for ws in segments for t in ws if is_env(t)]
    if env_anywhere and re.search(r'\bset\s+(-[a-z]*a|-o\s+allexport)\b', command):
        return env_anywhere[0]
    for ws in segments:
        while ws and (ws[0] in WRAPPERS or re.fullmatch(r'\w+=.*', ws[0])):
            ws = ws[1:]
        if not ws:
            continue
        cmd, args = os.path.basename(ws[0]), ws[1:]
        envs = [a for a in args if is_env(a)]
        if not envs:
            continue
        if cmd in ('source', '.') or cmd in PRINTERS:
            return envs[0]
        if cmd in GREPS and not any(SAFE_GREP.match(a) for a in args):
            return envs[0]
    return None


def main():
    try:
        data = json.load(sys.stdin)
        command = data.get('tool_input', {}).get('command', '')
    except Exception as e:  # noqa: BLE001 — fail-open
        print(f'guard_env: вход не разобран ({e}), команда пропущена', file=sys.stderr)
        return 0
    f = verdict(command)
    if f:
        print(json.dumps({'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny',
            'permissionDecisionReason': REASON.format(f=f),
        }}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
