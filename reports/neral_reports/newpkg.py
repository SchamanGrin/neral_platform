"""`report new` (R4): заготовка из трёх обязательных файлов, проходящая `validate`; черновик описания данных по
таблице базы (`--source`, `--table`); наследование готового пакета (`--from`)."""

import os
import re
from pathlib import Path

from .yamlio import dump_yaml, load

NUMERIC = {"smallint", "integer", "bigint", "numeric", "real", "double precision", "decimal", "money"}
TIME_NAMES = {"period", "month", "date", "day", "dt", "week", "year", "quarter"}
TIME_TYPES = {"date", "timestamp without time zone", "timestamp with time zone"}

PROVIDER = {"order": ["<провайдер>"], "allow_fallbacks": False, "require_parameters": True,
            "data_collection": "deny", "zdr": True}


def _report(rid: str, title: str) -> dict:
    return {
        "format_version": "1.0", "id": rid, "title": title, "locale": "ru-RU",
        "source": {"adapter": "postgres", "consistency": "none"},
        "params": {"type": "object", "additionalProperties": False, "required": [], "properties": {}},
        "scope": {"type": "object", "additionalProperties": False, "properties": {}},
        "model": {"id": "<модель — выбирается report eval>", "provider": dict(PROVIDER), "temperature": 0, "seed": 1},
        "gateway_key": f"reports/{rid}",
        "tools": [],
        "prepare": [],
        "claims": {"kinds": {"change": {"$preset": "change"}}},
    }


def _sample(rid: str, title: str) -> tuple[dict, dict]:
    rep = _report(rid, title)
    rep["params"]["required"] = ["current", "previous"]
    rep["params"]["properties"] = {"current": {"type": "string", "examples": ["2026-02"]},
                                   "previous": {"type": "string", "examples": ["2026-01"]}}
    rep["tools"] = ["compare", "decompose"]
    rep["prepare"] = [{"as": "total", "tool": "compare",
                       "args": {"metric": "amount", "current": "${params.current}", "previous": "${params.previous}"}}]
    ds = {"datasets": [{"name": "sales", "source": "public.sales", "fields": [
              {"name": "period", "expression": "period", "dimension": {"is_time": True}, "datatype": "string",
               "label": "Период"},
              {"name": "segment", "expression": "segment", "datatype": "string", "label": "Сегмент"}]}],
          "metrics": [{"name": "amount", "expression": "sum(amount)", "label": "Сумма", "unit": "rub",
                       "format": {"decimals": 0}, "additive": True}],
          "period": "period",
          "ai_context": "Опишите здесь, что это за данные и как их читать."}
    return rep, ds


TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$")


def _from_table(source_file: Path, table: str) -> dict:
    import psycopg
    conf = load(source_file) or {}
    dsn = os.environ.get(conf.get("dsn_env", ""), "")
    if not dsn:
        raise ValueError(f"переменная {conf.get('dsn_env')} с DSN источника не задана")
    if not TABLE_RE.match(table):
        raise ValueError("таблица — в виде схема.таблица")
    schema, name = table.split(".")
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        rows = conn.execute("SELECT column_name, data_type FROM information_schema.columns "
                            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                            (schema, name)).fetchall()
    return dataset_from_columns(table, rows)


def dataset_from_columns(table: str, columns) -> dict:
    """Черновик `dataset.yaml` по столбцам таблицы `[(имя, тип)]`: из каталога базы или из описания сервиса."""
    if not columns:
        raise ValueError(f"таблица {table} не найдена или нет прав на чтение")
    name = table.split(".")[1]
    fields, metrics, period = [], [], None
    for col, typ in columns:
        base = typ.split("(")[0].strip()
        f = {"name": col, "expression": col, "datatype": typ}
        if period is None and (col.lower() in TIME_NAMES or base in TIME_TYPES):
            period = col
            f["dimension"] = {"is_time": True}
        fields.append(f)
        if base in NUMERIC:
            metrics.append({"name": col, "expression": f"sum({col})", "additive": True,
                            "description": "черновик: проверьте агрегат и единицы"})
    ds = {"datasets": [{"name": name, "source": table, "fields": fields}], "metrics": metrics,
          "ai_context": "Черновик по каталогу базы: опишите смысл полей и показателей."}
    if period:
        ds["period"] = period
    return ds


def create(rid: str, directory: Path, source: Path | None = None, table: str | None = None,
           from_pkg: Path | None = None, columns=None, source_name: str | None = None, here: bool = False) -> Path:
    """Заготовка пакета. `here` — файлы прямо в `directory` (корень рабочего пространства автора); `columns` —
    столбцы таблицы из сервиса (без DSN), `source_name` — имя источника инсталляции (`source.name`, формат 1.1)."""
    if not re.match(r"^[a-z][a-z0-9_]*$", rid):
        raise ValueError("id отчёта — строчная латиница, цифры и _ (с буквы)")
    root = Path(directory) if here else Path(directory) / rid
    if here:
        if (root / "report.yaml").exists():
            raise ValueError(f"в {root} уже есть report.yaml — один отчёт на рабочее пространство")
    elif root.exists():
        raise ValueError(f"каталог {root} уже есть")
    title = "Новый отчёт"
    if from_pkg:
        base = Path(from_pkg).resolve()
        rel = os.path.relpath(base, root.resolve())
        rep = {"extends": f"{rel}/report.yaml", "id": rid, "title": title}
        ds = {"extends": f"{rel}/dataset.yaml"}
        method = (base / "methodology.md").read_text(encoding="utf-8")
    elif columns is not None and table:
        rep, ds = _report(rid, title), dataset_from_columns(table, columns)
        method = None
    elif source and table:
        rep, ds = _report(rid, title), _from_table(source, table)
        method = None
    else:
        rep, ds = _sample(rid, title)
        method = None
    if source_name and not from_pkg:
        rep["format_version"] = "1.1"
        rep["source"]["name"] = source_name
    root.mkdir(parents=True, exist_ok=here)
    (root / "report.yaml").write_text(dump_yaml(rep), encoding="utf-8")
    (root / "dataset.yaml").write_text(dump_yaml(ds), encoding="utf-8")
    (root / "methodology.md").write_text(method or (
        f"# {title}\n\n"
        "Для кого отчёт и на какой вопрос отвечает.\n\n"
        "## Методика\n\nЧто считается обязательно, как трактовать результаты, где можно копать глубже.\n\n"
        "## Инструкция модели\n\nКак писать выводы: только по фактам, числа — ссылками на факты.\n"), encoding="utf-8")
    return root
