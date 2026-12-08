"""Подготовка raw существующего demo-сценария Larch Valley к загрузке в ClickHouse.

Источник — demo/scenarios/larch_valley (штатные config.yaml, seed и model.calibrate);
своего генератора у Lab нет и значения модели не пересчитываются. Здесь только две
вещи:

  * контракт raw для ClickHouse — имена и порядок колонок, типы, DDL и грейн. Это
    адаптация demo/scenarios/larch_valley/sql/raw.sql (PostgreSQL) к ClickHouse; сам
    demo SQL и генератор не изменяются (mapping нужен, потому что demo грузит raw в
    PostgreSQL: date → Date, numeric(P, S) → Decimal(P, S), boolean → Bool, text →
    String, NULL → Nullable, bigint/integer/smallint → Int64/Int32/Int16);
  * экспорт всех raw-таблиц модели в CSV + manifest с provenance (источник, ревизия,
    seed, период, калибровка, проверки модели, счётчики и sha256 каждой таблицы).
    manifest и CSV читает lab/gen/loader.py — тот же путь загрузки, что у retail_small.

Генерация требует pandas/numpy/PyYAML — это зависимости demo (demo/requirements.txt),
в образ загрузчика они не входят. Поэтому подготовка каталога — отдельная команда на
стенде (lab/docs/larch-dataset.md), а в образе исполняется только чтение готового
набора и загрузка. Клик-хаус-типы загрузчик разбирает schema.parse_column, поэтому
toolkit контракта совпадает с retail: TABLES, COLUMN_TYPES, DDL, GRAIN, read_row.
"""

import argparse
import csv
import hashlib
import importlib
import json
import sys
from pathlib import Path

import schema

CASE = "larch_valley"
SOURCE = Path("demo") / "scenarios" / "larch_valley"  # относительно корня платформы

# Контракт raw в порядке колонок модели и demo raw.sql. Типы — ClickHouse; порядок
# колонок = порядок CSV = порядок INSERT. Nullable — единственное место, где в CSV
# допустима пустая строка.
COLUMN_TYPES = {
    "dim_date": [
        ("d", "Date"),
        ("dow", "Int16"),
        ("is_weekend", "Bool"),
        ("is_holiday", "Bool"),
        ("temp_c", "Decimal(4, 1)"),
        ("snow", "Bool"),
        ("season", "String"),
    ],
    "dim_forecast": [
        ("issued", "Date"),
        ("target", "Date"),
        ("temp_c", "Decimal(4, 1)"),
    ],
    "dim_direction": [
        ("direction", "String"),
        ("name", "String"),
        ("legal", "String"),
    ],
    "dim_object": [
        ("object", "String"),
        ("name", "String"),
        ("direction", "String"),
        ("open_from", "String"),
        ("open_to", "String"),
        ("capacity", "Nullable(Int32)"),
        ("unit", "Nullable(String)"),
    ],
    "dim_item": [
        ("item_id", "Int16"),
        ("object", "String"),
        ("item", "String"),
        ("name", "String"),
        ("kind", "String"),
    ],
    "dim_legal": [
        ("legal", "String"),
        ("name", "String"),
        ("system", "String"),
    ],
    "dim_guest": [
        ("guest_id", "Int32"),
        ("segment", "String"),
        ("format", "String"),
        ("b2x", "String"),
        ("created", "Date"),
        ("source", "String"),
    ],
    "dim_event": [
        ("event_id", "Int32"),
        ("name", "String"),
        ("kind", "String"),
        ("level", "Nullable(String)"),
        ("d", "Date"),
        ("object", "String"),
        ("players", "Int32"),
        ("value", "Decimal(12, 2)"),
        ("b2x", "String"),
    ],
    "dim_channel": [
        ("channel", "String"),
        ("name", "String"),
    ],
    "dim_campaign": [
        ("campaign", "String"),
        ("channel", "String"),
        ("name", "String"),
        ("interest", "String"),
    ],
    "fact_visit": [
        ("visit_id", "Int64"),
        ("d", "Date"),
        ("guest_id", "Nullable(Int32)"),
        ("segment", "String"),
        ("format", "String"),
    ],
    "fact_sale": [
        ("d", "Date"),
        ("hour", "Int16"),
        ("visit_id", "Nullable(Int64)"),
        ("guest_id", "Nullable(Int32)"),
        ("item_id", "Int16"),
        ("legal", "String"),
        ("qty", "Int32"),
        ("amount", "Decimal(12, 2)"),
        ("event_id", "Nullable(Int32)"),
    ],
    "fact_session": [
        ("d", "Date"),
        ("object", "String"),
        ("visit_id", "Int64"),
        ("t_in", "Decimal(4, 2)"),
        ("t_out", "Decimal(4, 2)"),
    ],
    "fact_start": [
        ("d", "Date"),
        ("hour", "Int16"),
        ("visit_id", "Int64"),
        ("guest_id", "Int32"),
        ("is_member", "Bool"),
        ("holes", "Int16"),
    ],
    "fact_booking": [
        ("booking_id", "Int32"),
        ("house_no", "Int16"),
        ("created", "Date"),
        ("d_from", "Date"),
        ("d_to", "Date"),
        ("guest_id", "Int32"),
        ("travel", "Bool"),
        ("price_night", "Decimal(10, 2)"),
    ],
    "fact_registration": [
        ("event_id", "Int32"),
        ("reg_date", "Date"),
    ],
    "fact_membership": [
        ("guest_id", "Int32"),
        ("season", "Int16"),
        ("kind", "String"),
        ("paid", "Date"),
        ("amount", "Decimal(12, 2)"),
        ("is_renewal", "Bool"),
    ],
    "fact_trial": [
        ("guest_id", "Int32"),
        ("d", "Date"),
        ("converted", "Nullable(Date)"),
    ],
    "fact_review": [
        ("review_id", "Int32"),
        ("d", "Date"),
        ("hour", "Int16"),
        ("object", "String"),
        ("platform", "String"),
        ("rating", "Int16"),
        ("topic", "Nullable(String)"),
        ("body", "String"),
    ],
    "fact_contact": [
        ("contact_id", "Int32"),
        ("d", "Date"),
        ("hour", "Int16"),
        ("kind", "String"),
        ("channel", "Nullable(String)"),
        ("campaign", "Nullable(String)"),
        ("b2x", "String"),
        ("interest", "String"),
        ("missed", "Bool"),
        ("called_back", "Bool"),
        ("lead", "Bool"),
        ("guest_id", "Nullable(Int32)"),
        ("paid_date", "Nullable(Date)"),
    ],
    "fact_deal": [
        ("deal_id", "Int32"),
        ("contact_id", "Int32"),
        ("created", "Date"),
        ("event_date", "Date"),
        ("kind", "String"),
        ("value", "Decimal(12, 2)"),
        ("status", "String"),
        ("closed", "Date"),
        ("event_id", "Nullable(Int32)"),
    ],
    "fact_ad_cost": [
        ("d", "Date"),
        ("channel", "String"),
        ("campaign", "Nullable(String)"),
        ("clicks", "Int32"),
        ("cost", "Decimal(12, 2)"),
    ],
    "fact_plan": [
        ("d", "Date"),
        ("direction", "String"),
        ("amount", "Decimal(14, 2)"),
    ],
}

TABLES = {name: [col for col, _ in cols] for name, cols in COLUMN_TYPES.items()}

# Ключ сортировки MergeTree: у справочников — их первичный ключ из demo raw.sql, у
# фактов — день или идентификатор строки. Уникальности не требует; грейн ниже.
ORDER_BY = {
    "dim_date": "d",
    "dim_forecast": "(issued, target)",
    "dim_direction": "direction",
    "dim_object": "object",
    "dim_item": "item_id",
    "dim_legal": "legal",
    "dim_guest": "guest_id",
    "dim_event": "event_id",
    "dim_channel": "channel",
    "dim_campaign": "campaign",
    "fact_visit": "visit_id",
    "fact_sale": "d",
    "fact_session": "d",
    "fact_start": "d",
    "fact_booking": "booking_id",
    "fact_registration": "(event_id, reg_date)",
    "fact_membership": "(guest_id, season)",
    "fact_trial": "(guest_id, d)",
    "fact_review": "review_id",
    "fact_contact": "contact_id",
    "fact_deal": "deal_id",
    "fact_ad_cost": "d",
    "fact_plan": "(d, direction)",
}

DDL = {
    name: (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        + ", ".join(f"{col} {ctype}" for col, ctype in cols)
        + f") ENGINE = MergeTree ORDER BY {ORDER_BY[name]}"
    )
    for name, cols in COLUMN_TYPES.items()
}

# Уникальные ключи справочников — ровно PRIMARY KEY из demo raw.sql (у фактов
# первичного ключа нет: грейн задан моделью и проверяется её собственными checks).
GRAIN = {
    "dim_date": ["d"],
    "dim_direction": ["direction"],
    "dim_object": ["object"],
    "dim_item": ["item_id"],
    "dim_legal": ["legal"],
    "dim_guest": ["guest_id"],
    "dim_event": ["event_id"],
    "dim_channel": ["channel"],
    "dim_campaign": ["campaign"],
}


def csv_name(table: str) -> str:
    """Имя файла набора: совпадает с именем таблицы (dim_date.csv)."""
    return schema.csv_name(table)


def read_row(name: str, row: list[str]) -> list:
    """Строка CSV → типизированные значения ClickHouse по контракту larch_valley."""
    return schema.read_row_with(COLUMN_TYPES, name, row)


def report_check(name: str, cols: list[str], rows: list[list[str]]) -> list[list[str]]:
    """Строки CSV с дубликатами ключа (cols) для проверок verify."""
    return schema.report_check_with(TABLES, name, cols, rows)


def scenario_dir() -> Path:
    """Каталог demo-сценария: работа идёт с существующей моделью, копии нет."""
    path = Path(__file__).resolve().parents[2] / SOURCE
    if not (path / "config.yaml").is_file():
        raise FileNotFoundError(
            f"нет demo-сценария {path}: подготовка набора выполняется из копии платформы "
            "(в образ загрузчика demo/ не входит)"
        )
    return path


def source_revision(root: Path) -> str:
    """Ревизия git, из которой взяты генератор и config.yaml (provenance)."""
    import subprocess

    try:
        return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def resolve_revision(revision: str | None = None) -> str:
    """Ревизия исходников для provenance: явная (--source-revision) или git копии платформы.

    Подготовка набора может идти из узкого staging-каталога без `.git` (рецепт
    lab/runtime/local-run.md: в контейнер монтируется только allowlist исходников, а не вся копия):
    git в таком каталоге недоступен, поэтому ревизию передаёт вызывающая сторона. Неизвестная
    ревизия — отказ: provenance без неё не записывается молча.
    """
    explicit = (revision or "").strip()
    if explicit:
        return explicit
    resolved = source_revision(scenario_dir())
    if resolved in ("", "unknown"):
        raise RuntimeError(
            "ревизия исходников не определена: подготовка идёт из каталога без git — передайте "
            "--source-revision <git HEAD копии платформы> (provenance без ревизии не пишется)"
        )
    return resolved


def ensure_checks_passed(checks: list[dict]) -> None:
    """Провал checks исходной модели — остановка экспорта, а не запись набора.

    model.checks проверяет данные до загрузки (положительные суммы, визит один на
    гостя в день, дом занят не более одной бронью в ночь). Набор с провалом не
    выдаётся кандидату: причины не скрываются, отчёт — в сообщении ошибки.
    """
    failed = [c for c in checks if not c.get("passed")]
    if failed:
        lines = "\n- ".join(
            f"{c.get('check_id')}: {c.get('check_name')} (ожидалось {c.get('expected')}, "
            f"фактически {c.get('actual')})" for c in failed
        )
        raise RuntimeError("проверки модели Larch Valley не пройдены:\n- " + lines)


def dataframe_records(df, columns: list[str]) -> list[list]:
    """DataFrame модели → строки Python-значений в порядке колонок контракта.

    columns — именно имена колонок (TABLES), а не пары имя/тип из COLUMN_TYPES:
    DataFrame выбирает колонки по строковому имени, tuple-ключ даёт KeyError.
    """
    import pandas as pd

    frame = df[list(columns)]  # нет колонки — KeyError: контракт и модель разошлись
    records = []
    for row in frame.itertuples(index=False, name=None):
        records.append([None if (_is_null(v) or pd.isna(v)) else v for v in row])
    return records


def _is_null(value) -> bool:
    return value is None or type(value).__name__ in ("NAType", "NaTType")


def prepare(seed: int, log=None, revision: str | None = None) -> tuple[dict, dict]:
    """Штатная калибровка модели → (records по таблицам, provenance для manifest).

    Используется существующий model.calibrate (config.yaml → seed → калибровка сюжетных
    дней) и model.checks; ни config, ни значения не правятся. Зависимости demo
    (pandas/numpy/PyYAML) обязательны — это отдельная команда на стенде.
    revision — ревизия исходников для provenance (см. resolve_revision).
    """
    demo = scenario_dir().parents[1]
    if str(demo) not in sys.path:
        sys.path.insert(0, str(demo))
    model = importlib.import_module("scenarios.larch_valley.generator.model")

    import yaml

    cfg = yaml.safe_load((scenario_dir() / "config.yaml").read_text(encoding="utf-8"))
    ds, scale, iterations = model.calibrate(cfg, seed, log=log or (lambda msg: None))
    checks = model.checks(ds, cfg)
    ensure_checks_passed(checks)
    records = {name: dataframe_records(ds.tables[name], TABLES[name]) for name in TABLES}
    provenance = {
        "source": str(SOURCE),
        "source_revision": resolve_revision(revision),
        "seed": int(seed),
        "period": {"first_day": str(cfg["start"]), "last_day": str(cfg["end"])},
        "calibration_iterations": int(iterations),
        "calibration_scale": {f"{d.isoformat()}|{direction}": round(float(v), 6)
                              for (d, direction), v in scale.items()},
        "model_checks": checks,
    }
    return records, provenance


def table_csv_rows(name: str, records: list[list]) -> list[list[str]]:
    """Строки модели → строки CSV по типам контракта (schema.format_value)."""
    cols = COLUMN_TYPES[name]
    return [[schema.format_value(ctype, value) for (_col, ctype), value in zip(cols, row)]
            for row in records]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_dataset(records: dict, out_dir: Path, provenance: dict) -> dict:
    """CSV (LF, без BOM) + manifest.json с provenance; возвращает manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    revision = provenance["source_revision"]
    manifest = {
        "case": CASE,
        "seed": provenance["seed"],
        "generator_version": f"demo-larch-valley@{revision[:12]}",
        "period": provenance["period"],
        "source": provenance["source"],
        "source_revision": revision,
        "calibration_iterations": provenance["calibration_iterations"],
        "calibration_scale": provenance["calibration_scale"],
        "model_checks": provenance["model_checks"],
        "tables": {},
    }
    for name in TABLES:  # порядок таблиц фиксирован контрактом
        rows = table_csv_rows(name, records[name])
        path = out_dir / csv_name(name)
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerows(rows)
        manifest["tables"][name] = {
            "rows": len(rows),
            "sha256": sha256_file(path),
            "columns": [list(col) for col in COLUMN_TYPES[name]],
        }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Подготовка raw Larch Valley (demo) для ClickHouse")
    parser.add_argument("--seed", type=int, default=42, help="seed модели (config.yaml: 42)")
    parser.add_argument("--out", type=Path, required=True, help="каталог набора (вне git)")
    parser.add_argument("--source-revision", default=None,
                        help="ревизия исходников для provenance; нужна при подготовке из каталога без .git")
    args = parser.parse_args()
    records, provenance = prepare(args.seed, log=lambda msg: print(msg), revision=args.source_revision)
    manifest = write_dataset(records, args.out, provenance)
    total = sum(info["rows"] for info in manifest["tables"].values())
    print(f"case={CASE} seed={args.seed} ревизия={provenance['source_revision'][:12]} "
          f"таблиц={len(manifest['tables'])} строк={total}")
    for name, info in manifest["tables"].items():
        print(f"  {name}: {info['rows']} строк, sha256 {info['sha256'][:12]}…")
    return 0


if __name__ == "__main__":
    sys.exit(main())
