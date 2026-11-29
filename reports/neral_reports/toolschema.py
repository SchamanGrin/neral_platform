"""JSON Schema аргументов тула из сигнатуры и Google-docstring — сразу в strict-форме провайдера (В5).

Strict-форма: `additionalProperties: false`, все аргументы в `required`, необязательные — `[T, "null"]`.
Поддержаны: str, int, float, bool, list[...] этих типов, Literal[...], Optional / `| None`. Остальное — ошибка.
"""

import inspect
import re
import types
import typing


class ToolSchemaError(Exception):
    pass


_SIMPLE = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _type_schema(tool: str, arg: str, ann) -> dict:
    origin = typing.get_origin(ann)
    if ann in _SIMPLE:
        return {"type": _SIMPLE[ann]}
    if origin is typing.Literal:
        vals = list(typing.get_args(ann))
        kinds = {type(v) for v in vals}
        if not kinds <= {str, int, float, bool}:
            raise ToolSchemaError(f"тул {tool}: аргумент {arg}: Literal только из строк и чисел")
        return {"type": _SIMPLE[kinds.pop()] if len(kinds) == 1 else ["string", "number"], "enum": vals}
    if origin in (list, typing.List):
        (item,) = typing.get_args(ann) or (None,)
        if item is None:
            raise ToolSchemaError(f"тул {tool}: аргумент {arg}: у list нужен тип элемента")
        return {"type": "array", "items": _type_schema(tool, arg, item)}
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(ann) if a is not type(None)]
        if len(args) == 1 and len(typing.get_args(ann)) == 2:
            return _nullable(_type_schema(tool, arg, args[0]))
    name = getattr(ann, "__name__", str(ann))
    raise ToolSchemaError(f"тул {tool}: аргумент {arg}: тип {name} не поддерживается "
                          "(str, int, float, bool, list[...], Literal[...], Optional[...])")


def _nullable(s: dict) -> dict:
    s = dict(s)
    if "enum" in s:   # перечень — через anyOf: [T, "null"] вместе с enum Anthropic отвергает
        desc = s.pop("description", None)
        return {"anyOf": [s, {"type": "null"}], **({"description": desc} if desc else {})}
    t = s["type"]
    s["type"] = (t if isinstance(t, list) else [t]) + (["null"] if "null" not in (t if isinstance(t, list) else [t]) else [])
    return s


def is_nullable(s: dict) -> bool:
    return "null" in str(s.get("type")) or any(x.get("type") == "null" for x in s.get("anyOf", []))


def parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    doc = inspect.cleandoc(doc or "")
    parts = re.split(r"\n\s*Args:\s*\n", doc, maxsplit=1)
    summary = parts[0].strip()
    args: dict[str, str] = {}
    if len(parts) == 2:
        current = None
        for line in parts[1].splitlines():
            m = re.match(r"\s*(\w+)\s*(?:\([^)]*\))?:\s*(.*)", line)
            if m and not line.startswith(" " * 8):
                current = m.group(1)
                args[current] = m.group(2).strip()
            elif current and line.strip():
                args[current] += " " + line.strip()
    return summary, args


def build(fn) -> dict:
    """{name, description, parameters} — описание функции для модели (формат OpenAI tools)."""
    name = fn.__name__
    try:
        hints = typing.get_type_hints(fn)
    except Exception as e:  # noqa: BLE001 — аннотация, которую нельзя вычислить
        raise ToolSchemaError(f"тул {name}: аннотации не читаются: {e}") from None
    params = list(inspect.signature(fn).parameters.values())
    if not params:
        raise ToolSchemaError(f"тул {name}: первый аргумент — Query (доступ к данным)")
    summary, docs = parse_docstring(fn.__doc__)
    props, required = {}, []
    for p in params[1:]:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise ToolSchemaError(f"тул {name}: *args и **kwargs не поддерживаются")
        if p.name not in hints:
            raise ToolSchemaError(f"тул {name}: у аргумента {p.name} нет аннотации типа")
        s = _type_schema(name, p.name, hints[p.name])
        if p.default is not inspect.Parameter.empty:
            s = _nullable(s)
        if docs.get(p.name):
            s["description"] = docs[p.name]
        props[p.name] = s
        required.append(p.name)
    return {"name": name, "description": summary or name,
            "parameters": {"type": "object", "properties": props, "required": required, "additionalProperties": False}}
