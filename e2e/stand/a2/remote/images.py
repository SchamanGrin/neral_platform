"""Сторонние образы, которые возьмут тесты и проверки (R9): python3 -I images.py <каталог>…

Ищет в коде каталогов: закреплённые по digest ссылки `имя:тег@sha256:…` (compose, Dockerfile, скрипты), строки
`image:` в compose (с подстановкой `${VAR:-умолчание}`) и присваивания `…IMAGE… = "имя:тег"` в Python. Образы,
собираемые на месте (`neral-…`, ссылки с неразрешённой переменной, без тега), пропускаются. Вывод — по строке на образ.
"""

import re
import sys
from pathlib import Path

REF = r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*:[A-Za-z0-9][A-Za-z0-9._-]*"
PINNED = re.compile(rf"({REF}@sha256:[0-9a-f]{{64}})")
IMAGE_LINE = re.compile(r"^\s*image:\s*['\"]?([^'\"\s#]+)")
PY_ASSIGN = re.compile(r"\b\w*image\w*\s*=.*", re.I)
QUOTED = re.compile(rf"[\"']({REF})[\"']")
DEFAULT = re.compile(r"\$\{[A-Z0-9_]+:-([^}]+)\}")
SKIP_DIRS = {".git", ".venv", "node_modules", "build", "__pycache__", "results"}
SUFFIXES = {".yml", ".yaml", ".py", ".sh", ".ts", ".mk", ""}


def files(root: Path):
    if root.is_file():
        yield root
        return
    for p in root.rglob("*"):
        if p.is_file() and not (SKIP_DIRS & set(p.relative_to(root).parts)) and \
                (p.suffix in SUFFIXES or p.name.startswith("Dockerfile")) and p.stat().st_size < 1_000_000:
            yield p


def ok(ref: str) -> bool:
    name = ref.split("@")[0].rsplit(":", 1)[0]
    return ":" in ref and "$" not in ref and not name.startswith("neral") and len(name.split("/")[-1]) >= 3


def scan(path: Path) -> set[str]:
    found = set()
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return found
    pinned = set(PINNED.findall(text))
    found |= pinned
    bare = {p.split("@")[0] for p in pinned}
    for line in text.splitlines():
        m = IMAGE_LINE.match(line)
        if m:
            ref = DEFAULT.sub(lambda d: d.group(1), m.group(1))
            if ok(ref) and ref not in bare:
                found.add(ref)
        if path.suffix == ".py" and PY_ASSIGN.search(line):
            q = QUOTED.findall(line)
            if q and ok(q[-1]):
                found.add(q[-1])
    return found


def main(dirs: list[str]):
    out = set()
    for d in dirs:
        p = Path(d)
        if p.exists():
            for f in files(p):
                out |= scan(f)
    # закреплённый по digest и тот же образ по тегу — разные ссылки: тесты берут образ по тегу, compose — по digest
    for r in sorted(out):
        print(r)


if __name__ == "__main__":
    main(sys.argv[1:])
