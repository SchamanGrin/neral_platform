"""Разбор `queries.sql`: блоки `-- name: <имя>`, параметры `:имя` (приведение `::тип` параметром не считается)."""

import re

_NAME = re.compile(r"^\s*--\s*name:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")
_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


class Query:
    def __init__(self, name: str, text: str, line: int):
        self.name = name
        self.text = text.strip()
        self.line = line

    @property
    def params(self) -> list[str]:
        out = []
        for m in _PARAM.finditer(_strip_literals(self.text)):
            if m.group(1) not in out:
                out.append(m.group(1))
        return out


def _strip_literals(sql: str) -> str:
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return re.sub(r"--[^\n]*", "", sql)


def parse(text: str) -> tuple[dict[str, Query], list[tuple[int, str]]]:
    """→ (запросы по имени, ошибки [(строка, сообщение)])."""
    queries: dict[str, Query] = {}
    errors: list[tuple[int, str]] = []
    name, start, buf = None, 0, []
    lines = text.splitlines()

    def flush():
        if name is None:
            if "".join(buf).strip() and _strip_literals("\n".join(buf)).strip():
                errors.append((1, "текст до первого `-- name:` — каждый запрос начинается строкой `-- name: <имя>`"))
            return
        body = "\n".join(buf).strip().rstrip(";").strip()
        if not body:
            errors.append((start, f"запрос {name} пуст"))
        elif name in queries:
            errors.append((start, f"запрос {name} объявлен дважды"))
        else:
            queries[name] = Query(name, body, start)

    for i, line in enumerate(lines, 1):
        m = _NAME.match(line)
        if m:
            flush()
            name, start, buf = m.group(1), i, []
        else:
            buf.append(line)
    flush()
    return queries, errors


def to_server(text: str, params: list[str]) -> str:
    """`:имя` → `%(имя)s` (серверные параметры драйвера); текст запроса не склеивается со значениями."""
    def sub(m):
        return f"%({m.group(1)})s" if m.group(1) in params else m.group(0)
    escaped = text.replace("%", "%%")
    return _PARAM.sub(sub, escaped)
