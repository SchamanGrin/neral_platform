"""Тесты подключения raw Larch Valley (demo) к ClickHouse: контракт, экспорт, загрузка.

Проверяется без docker и без demo-зависимостей (pandas/numpy/PyYAML): контракт
lab/gen/larch_valley.py, сверка с demo sql/raw.sql, вызов prepare → dataframe_records
с подменёнными yaml/pandas/DataFrame-моделью, запись CSV/manifest с provenance,
roundtrip null/date/decimal/bool через schema.parse_column и загрузка в ClickHouse на
fake-клиенте — тем же loader.load_dataset, что вызывается из runtime (`lab.sh reset-raw`).
Штатная калибровка настоящей demo-модели требует зависимостей demo и проверяется на
стенде отдельной командой (lab/docs/larch-dataset.md) — живой тест помечен skip.
Запуск: cd lab/gen && python3 -m unittest -v test_larch_valley
"""

import csv
import json
import re
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

import larch_valley
import loader
import schema
import verify
from larch_valley import COLUMN_TYPES, DDL, GRAIN, TABLES

try:  # зависимости demo: есть только там, где готовится набор
    import pandas  # noqa: F401
    import yaml  # noqa: F401

    HAS_DEMO_DEPS = True
except ImportError:
    HAS_DEMO_DEPS = False

PROVENANCE = {
    "source": str(larch_valley.SOURCE),
    "source_revision": "0" * 40,
    "seed": 42,
    "period": {"first_day": "2024-05-01", "last_day": "2026-06-14"},
    "calibration_iterations": 3,
    "calibration_scale": {"2026-06-14|golf": 1.02},
    "model_checks": [
        {"check_id": "MODEL_positive", "check_name": "Суммы продаж положительны",
         "expected": "> 0", "actual": "мин. 250", "passed": True},
    ],
}

# Минимальный набор: по строке на таблицу. Значения взяты по контракту и включают
# NULL (Nullable), Date, Decimal и Bool — ровно то, что проверяется roundtrip.
ROWS = {
    "dim_date": [[date(2024, 5, 1), 3, False, False, Decimal("12.5"), False, "shoulder"]],
    "dim_forecast": [[date(2024, 5, 1), date(2024, 5, 2), Decimal("13.4")]],
    "dim_direction": [["golf", "Гольф", "sport"]],
    "dim_object": [
        ["course", "Гольф-поле, 18 лунок", "golf", "05-01", "10-15", 64, "стартов в день"],
        ["academy", "Гольф-академия", "golf", "05-01", "10-15", None, None],
    ],
    "dim_item": [[1, "course", "green_18", "Грин-фи, 18 лунок", "Грин-фи гостей"]],
    "dim_legal": [["sport", "ООО «Лиственничная долина»", "1С Фитнес"]],
    "dim_guest": [[1, "member", "family", "b2c", date(2024, 4, 30), "base"]],
    "dim_event": [[1, "Кубок долины", "tournament", None, date(2025, 6, 14), "course", 64,
                   Decimal("120000"), "b2c"]],
    "dim_channel": [["direct", "Директ"]],
    "dim_campaign": [["golf_summer", "direct", "Гольф лето", "golf"]],
    "fact_visit": [[1, date(2024, 5, 1), None, "guest", "solo"]],
    "fact_sale": [[date(2024, 5, 1), 12, None, None, 1, "sport", 1, Decimal("4500.0"), None]],
    "fact_session": [[date(2024, 5, 1), "pool", 1, Decimal("9.5"), Decimal("11")]],
    "fact_start": [[date(2024, 5, 1), 9, 1, 1, True, 18]],
    "fact_booking": [[1, 3, date(2024, 5, 1), date(2024, 5, 10), date(2024, 5, 12), 1, False,
                      Decimal("15000")]],
    "fact_registration": [[1, date(2025, 6, 1)]],
    "fact_membership": [[1, 2025, "individual", date(2025, 1, 15), Decimal("150000"), True]],
    "fact_trial": [[1, date(2024, 6, 1), None]],
    "fact_review": [[1, date(2024, 6, 1), 18, "restaurant", "yandex", 2, None, "Долго ждали"]],
    "fact_contact": [[1, date(2024, 6, 1), 11, "call", None, None, "b2c", "golf_academy",
                      False, True, True, None, None]],
    "fact_deal": [[1, 1, date(2024, 6, 1), date(2024, 7, 1), "private", Decimal("250000"), "won",
                   date(2024, 6, 20), None]],
    "fact_ad_cost": [[date(2024, 6, 1), "direct", None, 120, Decimal("3000")]],
    "fact_plan": [[date(2024, 6, 1), "golf", Decimal("500000")]],
}


def write_minimal_dataset(out: Path) -> dict:
    return larch_valley.write_dataset(ROWS, out, PROVENANCE)


RAW_SQL = Path(larch_valley.__file__).resolve().parents[2] / larch_valley.SOURCE / "sql" / "raw.sql"

# Источник объявления типов: PostgreSQL demo raw.sql → ClickHouse. Разбор узкий: только
# строки колонок CREATE TABLE, без выражений, индексов и прочего SQL.
RAW_TYPE_MAP = {"date": "Date", "smallint": "Int16", "integer": "Int32", "bigint": "Int64",
                "boolean": "Bool", "text": "String"}


def clickhouse_type(sql_type: str, nullable: bool) -> str:
    """Тип колонки demo raw.sql → тип колонки контракта ClickHouse."""
    numeric = re.fullmatch(r"numeric\(\s*(\d+)\s*,\s*(\d+)\s*\)", sql_type)
    base = f"Decimal({numeric.group(1)}, {numeric.group(2)})" if numeric else RAW_TYPE_MAP[sql_type]
    return f"Nullable({base})" if nullable else base


def parse_raw_sql(path: Path) -> dict[str, dict]:
    """Таблицы demo raw.sql: колонки в объявленном порядке (имя, тип) и PRIMARY KEY."""
    tables = {}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("--")[0].rstrip()
        header = re.fullmatch(r"CREATE TABLE \{schema\}\.(\w+) \(", line.strip())
        if header:
            current = tables[header.group(1)] = {"columns": [], "primary_key": []}
            continue
        if current is None:
            continue
        if line.strip() == ");":
            current = None
            continue
        column = re.fullmatch(r"\s+(\w+)\s+([a-z]+(?:\(\s*\d+\s*,\s*\d+\s*\))?)(.*)", line)
        if column is None:
            continue
        name, sql_type, rest = column.groups()
        # PRIMARY KEY в PostgreSQL подразумевает NOT NULL: в demo raw.sql NOT NULL у таких
        # колонок не написан, а контракт держит их не-null.
        nullable = "NOT NULL" not in rest and "PRIMARY KEY" not in rest
        current["columns"].append((name, clickhouse_type(sql_type, nullable)))
        if "PRIMARY KEY" in rest:
            current["primary_key"].append(name)
    return tables


class _SelectedFrame:
    """Результат выбора колонок: строки Python-значений в запрошенном порядке."""

    def __init__(self, rows: list[tuple]):
        self._rows = rows

    def itertuples(self, index: bool = True, name=None):
        if index or name is not None:
            raise AssertionError("dataframe_records ожидает itertuples(index=False, name=None)")
        return iter(self._rows)


class DataFrameDouble:
    """Замена pd.DataFrame модели: выбор колонок только по строковым именам.

    Как и pandas, tuple-ключ (пара имя/тип из COLUMN_TYPES) колонкой не является —
    именно на этом падал prepare; тест такую ошибку не маскирует.
    """

    def __init__(self, columns: list[str], rows: list[list]):
        self.columns = list(columns)
        self._rows = [list(row) for row in rows]

    def __getitem__(self, keys):
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise KeyError(f"колонки DataFrame выбираются по именам, получено {keys!r}")
        position = {col: i for i, col in enumerate(self.columns)}
        missing = [k for k in keys if k not in position]
        if missing:
            raise KeyError(missing)
        return _SelectedFrame([tuple(row[position[k]] for k in keys) for row in self._rows])


def fake_model(tables: dict[str, DataFrameDouble]):
    """Двойник model: calibrate возвращает таблицы, checks — успешные проверки."""

    class Dataset:
        def __init__(self, tables):
            self.tables = tables

    class Model:
        @staticmethod
        def calibrate(cfg, seed, log=None):
            if seed != 42:
                raise AssertionError(f"prepare передал seed={seed}")
            return Dataset(tables), {(date(2026, 5, 1), "golf"): 1.02}, 3

        @staticmethod
        def checks(ds, cfg):
            return PROVENANCE["model_checks"]

    return Model


@contextmanager
def demo_doubles(model):
    """Подмена demo-зависимостей prepare: yaml, pandas и импорт модуля модели."""
    yaml_double = types.ModuleType("yaml")

    def load_config(text):
        """Значения подменены, но prepare обязан прочитать demo config.yaml."""
        if "seed: 42" not in text or "start:" not in text:
            raise AssertionError(f"prepare прочитал не demo config.yaml: {text[:40]!r}")
        return {"start": date(2024, 5, 1), "end": date(2026, 6, 14)}

    yaml_double.safe_load = load_config
    pandas_double = types.ModuleType("pandas")
    pandas_double.isna = lambda v: isinstance(v, float) and v != v
    importlib_double = types.SimpleNamespace(import_module=lambda name: model)
    with mock.patch.dict(sys.modules, {"yaml": yaml_double, "pandas": pandas_double}), \
            mock.patch.object(larch_valley, "importlib", importlib_double), \
            mock.patch.object(sys, "path", list(sys.path)):
        yield


class PrepareTest(unittest.TestCase):
    """prepare → dataframe_records без demo-зависимостей: выбор колонок по именам."""

    def test_prepare_exports_tables_by_column_names(self):
        """Каждая таблица модели выгружена в порядке контракта и со своими значениями."""
        tables = {name: DataFrameDouble(TABLES[name], ROWS[name]) for name in TABLES}
        with demo_doubles(fake_model(tables)):
            records, provenance = larch_valley.prepare(42)
        self.assertEqual(set(records), set(TABLES))
        for name in TABLES:
            with self.subTest(table=name):
                self.assertEqual(records[name], ROWS[name], f"{name}: строки/порядок колонок")
        self.assertEqual(records["fact_sale"][0][7], Decimal("4500.0"))
        self.assertIsNone(records["fact_trial"][0][2])
        self.assertEqual(provenance["seed"], 42)
        self.assertEqual(provenance["period"],
                         {"first_day": "2024-05-01", "last_day": "2026-06-14"})
        self.assertEqual(provenance["calibration_iterations"], 3)
        self.assertEqual(provenance["calibration_scale"], {"2026-05-01|golf": 1.02})
        self.assertTrue(all(c["passed"] for c in provenance["model_checks"]))

    def test_prepare_refuses_model_table_without_contract_column(self):
        """Нет колонки контракта в таблице модели — явный KeyError, а не пропуск колонки."""
        tables = {name: DataFrameDouble(TABLES[name], ROWS[name]) for name in TABLES}
        tables["fact_sale"] = DataFrameDouble(TABLES["fact_sale"][:-1], [ROWS["fact_sale"][0][:-1]])
        with demo_doubles(fake_model(tables)):
            with self.assertRaises(KeyError):
                larch_valley.prepare(42)

    def test_prepare_stops_when_model_check_failed(self):
        """Провал model.checks останавливает экспорт до выгрузки таблиц."""
        tables = {name: DataFrameDouble(TABLES[name], ROWS[name]) for name in TABLES}
        model = fake_model(tables)
        model.checks = lambda ds, cfg: [{"check_id": "MODEL_positive", "check_name": "Суммы",
                                        "expected": "> 0", "actual": "мин. -5", "passed": False}]
        with demo_doubles(model):
            with self.assertRaises(RuntimeError):
                larch_valley.prepare(42)

    def test_explicit_source_revision_goes_to_provenance(self):
        """Подготовка из staging без .git: ревизию передаёт вызывающая сторона, git не спрашивается."""
        tables = {name: DataFrameDouble(TABLES[name], ROWS[name]) for name in TABLES}
        revision = "1" * 40
        with demo_doubles(fake_model(tables)), \
                mock.patch.object(larch_valley, "source_revision",
                                  side_effect=AssertionError("git спрошен при явной ревизии")):
            _records, provenance = larch_valley.prepare(42, revision=revision)
        self.assertEqual(provenance["source_revision"], revision)

    def test_unknown_revision_stops_generation(self):
        """Каталог без git и без --source-revision: отказ, а не manifest с ревизией «unknown»."""
        tables = {name: DataFrameDouble(TABLES[name], ROWS[name]) for name in TABLES}
        with demo_doubles(fake_model(tables)), \
                mock.patch.object(larch_valley, "source_revision", return_value="unknown"):
            with self.assertRaises(RuntimeError) as caught:
                larch_valley.prepare(42)
        self.assertIn("--source-revision", str(caught.exception))


class ContractTest(unittest.TestCase):
    """Mapping raw Larch Valley (PostgreSQL, demo sql/raw.sql) → ClickHouse."""

    def test_all_tables_have_columns_ddl_and_sort_key(self):
        self.assertEqual(set(TABLES), set(COLUMN_TYPES))
        self.assertEqual(set(TABLES), set(DDL))
        self.assertEqual(set(TABLES), set(larch_valley.ORDER_BY))
        self.assertEqual(len(TABLES), 23, "состав таблиц Larch Valley изменился")
        for name, cols in COLUMN_TYPES.items():
            self.assertTrue(cols, name)
            self.assertEqual(TABLES[name], [c for c, _t in cols], name)
            for col in TABLES[name]:
                self.assertIn(f"{col} ", DDL[name], f"{name}.{col} нет в DDL")

    def test_fact_sale_mapping(self):
        """Типы и порядок колонок факта продаж: NULL-ссылки, деньги, день."""
        self.assertEqual(
            COLUMN_TYPES["fact_sale"],
            [("d", "Date"), ("hour", "Int16"), ("visit_id", "Nullable(Int64)"),
             ("guest_id", "Nullable(Int32)"), ("item_id", "Int16"), ("legal", "String"),
             ("qty", "Int32"), ("amount", "Decimal(12, 2)"), ("event_id", "Nullable(Int32)")],
        )
        self.assertIn("guest_id Nullable(Int32)", DDL["fact_sale"])
        self.assertIn("amount Decimal(12, 2)", DDL["fact_sale"])
        self.assertIn("ENGINE = MergeTree", DDL["fact_sale"])

    def test_boolean_and_nullable_shape(self):
        """boolean demo → Bool, nullable text/integer → Nullable, numeric(P, S) → Decimal(P, S)."""
        self.assertIn(("is_weekend", "Bool"), COLUMN_TYPES["dim_date"])
        self.assertIn(("temp_c", "Decimal(4, 1)"), COLUMN_TYPES["dim_date"])
        self.assertIn(("converted", "Nullable(Date)"), COLUMN_TYPES["fact_trial"])
        self.assertIn(("topic", "Nullable(String)"), COLUMN_TYPES["fact_review"])
        self.assertIn(("capacity", "Nullable(Int32)"), COLUMN_TYPES["dim_object"])

    def test_grain_matches_declared_primary_keys(self):
        for name, cols in GRAIN.items():
            self.assertIn(name, TABLES)
            for col in cols:
                self.assertIn(col, TABLES[name], f"грейн {name}.{col} отсутствует в контракте")

    def test_contract_matches_demo_raw_sql(self):
        """Полный состав таблиц, колонок, типов и грейна сверяется с demo sql/raw.sql."""
        raw = parse_raw_sql(RAW_SQL)
        self.assertEqual(set(raw), set(COLUMN_TYPES), "состав таблиц разошёлся с demo raw.sql")
        for name, table in raw.items():
            with self.subTest(table=name):
                self.assertEqual(COLUMN_TYPES[name], table["columns"],
                                 f"{name}: колонки/типы/порядок разошлись с demo raw.sql")
                self.assertEqual(GRAIN.get(name, []), table["primary_key"],
                                 f"{name}: грейн разошёлся с PRIMARY KEY demo raw.sql")

    def test_csv_name(self):
        self.assertEqual(larch_valley.csv_name("fact_sale"), "fact_sale.csv")


class FormatRoundtripTest(unittest.TestCase):
    """Значение модели → CSV → типизированное значение для ClickHouse."""

    def test_null_date_decimal_bool(self):
        cases = [
            ("Nullable(Date)", None, ""),
            ("Nullable(Int32)", None, ""),
            ("Date", datetime(2024, 5, 1, 12, 30), "2024-05-01"),  # Timestamp/date → Date
            ("Decimal(12, 2)", Decimal("1250.0"), "1250.00"),
            ("Decimal(12, 2)", 4500.0, "4500.00"),
            ("Decimal(4, 1)", -13.5, "-13.5"),
            ("Bool", True, "true"),
            ("Bool", False, "false"),
            ("Int32", 64, "64"),
        ]
        for col_type, value, expected in cases:
            with self.subTest(col_type=col_type, value=value):
                text = schema.format_value(col_type, value)
                self.assertEqual(text, expected)
                parsed = schema.parse_column(col_type, text)
                if value is None:
                    self.assertIsNone(parsed)
                elif isinstance(value, Decimal):
                    self.assertEqual(parsed, value)

    def test_decimal_precision_scale_is_not_silently_rounded(self):
        with self.assertRaises(ValueError):
            schema.format_value("Decimal(4, 1)", Decimal("13.55"))  # лишний масштаб
        with self.assertRaises(ValueError):
            schema.format_value("Decimal(4, 1)", Decimal("1234.5"))  # переполнение
        self.assertEqual(schema.format_value("Decimal(4, 1)", Decimal("-13.5")), "-13.5")

    def test_none_only_in_nullable(self):
        with self.assertRaises(ValueError):
            schema.format_value("Date", None)
        with self.assertRaises(ValueError):
            schema.format_value("String", None)

    def test_parse_rejects_out_of_contract(self):
        for col_type, bad in (("Bool", "1"), ("Bool", "True"), ("Int16", "40000"),
                              ("Date", "2024/05/01"), ("Decimal(4, 2)", "1.234")):
            with self.subTest(col_type=col_type, bad=bad):
                with self.assertRaises(ValueError):
                    schema.parse_column(col_type, bad)


class FakeClient:
    """Fake ClickHouse: моделирует состояние таблиц, как clickhouse-driver execute."""

    def __init__(self, column_types=COLUMN_TYPES):
        self.column_types = column_types
        self.executed = []
        self.tables = {}
        self.describe = {}

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if sql.startswith("CREATE TABLE IF NOT EXISTS "):
            self.tables.setdefault(sql.split()[5], [])
        elif sql.startswith("TRUNCATE TABLE "):
            self.tables[sql.split()[-1]] = []
        elif sql.startswith("INSERT INTO "):
            self.tables.setdefault(sql.split()[2], []).extend(params or [])
        elif sql.startswith("SELECT count() FROM "):
            return [[len(self.tables.get(sql.split()[-1], []))]]
        elif sql.startswith("SHOW TABLES FROM "):
            like = sql.split("LIKE '")[1].rstrip("'")
            return [[t] for t in self.tables if t.split(".")[-1] == like]
        elif sql.startswith("DESCRIBE TABLE "):
            table = sql.split()[2]
            preset = self.describe.get(table)
            if preset is not None:
                return preset
            return [[c, t] for c, t in self.column_types[table.split(".")[1]]]
        return None

    def count(self, table):
        return len(self.tables.get(table, []))


class DatasetTest(unittest.TestCase):
    """CSV + manifest с provenance и проверки набора до разрушающей замены."""

    def test_manifest_has_provenance_and_all_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            self.assertEqual(manifest["case"], "larch_valley")
            self.assertEqual(manifest["seed"], 42)
            self.assertEqual(manifest["source"], str(larch_valley.SOURCE))
            self.assertEqual(manifest["source_revision"], "0" * 40)
            self.assertEqual(manifest["calibration_iterations"], 3)
            self.assertEqual(manifest["model_checks"], PROVENANCE["model_checks"])
            self.assertEqual(manifest["period"], PROVENANCE["period"])
            self.assertEqual(set(manifest["tables"]), set(TABLES))
            self.assertEqual(manifest["tables"]["fact_sale"]["rows"], 1)
            self.assertEqual([c[0] for c in manifest["tables"]["fact_sale"]["columns"]],
                             TABLES["fact_sale"])
            verify.load_manifest(out)

    def test_dataset_passes_preflight_under_own_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            verify.verify_files(out, manifest, larch_valley)
            self.assertEqual(verify.preflight_checks(out, manifest, larch_valley), [])

    def test_roundtrip_keeps_values_nulls_and_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            write_minimal_dataset(out)
            with open(out / "fact_sale.csv", newline="", encoding="utf-8") as f:
                row = next(csv.reader(f))
            self.assertEqual(row[0], "2024-05-01")
            self.assertEqual(row[7], "4500.00", "денежная точность в CSV")
            typed = larch_valley.read_row("fact_sale", row)
            self.assertEqual(typed[0], date(2024, 5, 1))
            self.assertIsNone(typed[2], "NULL visit_id")
            self.assertIsNone(typed[3], "NULL guest_id")
            self.assertEqual(typed[7], Decimal("4500.00"))
            with open(out / "dim_date.csv", newline="", encoding="utf-8") as f:
                day = larch_valley.read_row("dim_date", next(csv.reader(f)))
            self.assertEqual(day[0], date(2024, 5, 1))
            self.assertIs(day[2], False, "Bool из CSV")
            self.assertEqual(day[4], Decimal("12.5"))
            with open(out / "fact_trial.csv", newline="", encoding="utf-8") as f:
                trial = larch_valley.read_row("fact_trial", next(csv.reader(f)))
            self.assertIsNone(trial[2], "Nullable(Date) NULL")

    def test_tampered_csv_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            path = out / "fact_plan.csv"
            path.write_text(path.read_text(encoding="utf-8") + "2024-06-02\tgolf\t10.00\n",
                            encoding="utf-8")
            with self.assertRaises(ValueError):
                verify.verify_files(out, manifest, larch_valley)

    def test_bad_value_format_is_refused_before_any_db_command(self):
        """Битое значение в CSV ловится preflight по контракту набора: команд в БД нет."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            path = out / "dim_date.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f, lineterminator="\n").writerow(
                    ["2024-05-01", "3", "true", "true", "22.55", "false", "summer"])
            manifest["tables"]["dim_date"]["sha256"] = larch_valley.sha256_file(path)
            (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            problems = verify.preflight_checks(out, manifest, larch_valley)
            self.assertTrue(any("dim_date" in p for p in problems), problems)
            fake = FakeClient()
            with self.assertRaises(ValueError):
                loader.load_dataset(fake, out, "larch_valley")
            self.assertEqual(fake.executed, [], "команды в БД не должны уходить")


class LarchLoaderTest(unittest.TestCase):
    """Диспетчер загрузчика и загрузка набора Larch Valley в ClickHouse (fake)."""

    def test_contract_for_case(self):
        self.assertIs(loader.contract_for("retail_small"), schema)
        self.assertIs(loader.contract_for("larch_valley"), larch_valley)
        with self.assertRaises(ValueError):
            loader.contract_for("unknown_case")

    def test_load_dataset_uses_larch_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            fake = FakeClient()
            summary = loader.load_dataset(fake, out, "larch_valley")
            sqls = [s for s, _ in fake.executed]
            self.assertIn("CREATE DATABASE IF NOT EXISTS larch_valley", sqls)
            self.assertEqual(len([s for s in sqls if s.startswith("CREATE TABLE")]), len(TABLES))
            self.assertEqual(len([s for s in sqls if s.startswith("TRUNCATE TABLE")]), len(TABLES))
            self.assertEqual(len([s for s in sqls if s.startswith("INSERT INTO")]), len(TABLES))
            self.assertEqual(summary["counts"],
                             {n: manifest["tables"][n]["rows"] for n in TABLES})
            # типизированные строки уходят в INSERT, а не строки CSV
            inserted = fake.tables["larch_valley.fact_sale"][0]
            self.assertEqual(inserted[0], date(2024, 5, 1))
            self.assertIsNone(inserted[2])
            self.assertEqual(inserted[7], Decimal("4500.00"))
            self.assertEqual(fake.count("larch_valley.fact_plan"), 1)

    def test_existing_table_of_other_contract_aborts_before_truncate(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            write_minimal_dataset(out)
            fake = FakeClient()
            fake.describe = {"larch_valley.fact_sale": [["d", "Date"], ["amount", "Decimal(12, 2)"]]}
            fake.tables["larch_valley.fact_sale"] = [["старые", "данные"]]
            with self.assertRaises(RuntimeError):
                loader.load_dataset(fake, out, "larch_valley")
            sqls = [s for s, _ in fake.executed]
            self.assertNotIn("TRUNCATE TABLE larch_valley.fact_sale", sqls)
            self.assertEqual(fake.count("larch_valley.fact_sale"), 1)

    def test_unknown_case_in_manifest_is_explicit_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "larch"
            manifest = write_minimal_dataset(out)
            manifest["case"] = "mystery"
            (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            fake = FakeClient()
            with self.assertRaises(ValueError):
                loader.load_dataset(fake, out, "larch_valley")
            self.assertEqual(fake.executed, [])

    def test_retail_dataset_still_uses_retail_contract(self):
        """Новый путь не меняет default: набор retail_small грузится своим контрактом."""
        import generator

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "retail"
            manifest = generator.write_dataset(generator.generate(11), out, 11)
            summary = loader.load_dataset(FakeClient(schema.COLUMN_TYPES), out, "retail")
            self.assertEqual(summary["manifest"], manifest)
            self.assertEqual(set(summary["counts"]), set(schema.TABLES))


class ModelChecksTest(unittest.TestCase):
    """Провал checks исходной модели останавливает экспорт, а не скрывается."""

    def test_failed_check_raises_with_details(self):
        checks = [{"check_id": "MODEL_positive", "check_name": "Суммы продаж положительны",
                    "expected": "> 0", "actual": "мин. -5", "passed": False}]
        with self.assertRaises(RuntimeError) as ctx:
            larch_valley.ensure_checks_passed(checks)
        self.assertIn("MODEL_positive", str(ctx.exception))
        self.assertIn("мин. -5", str(ctx.exception))

    def test_all_passed_check_passes(self):
        larch_valley.ensure_checks_passed(PROVENANCE["model_checks"])

    @unittest.skipUnless(HAS_DEMO_DEPS, "нет зависимостей demo (pandas/numpy/PyYAML): "
                                        "генерация проверяется на стенде — lab/docs/larch-dataset.md")
    def test_prepare_calls_model_calibrate_and_checks(self):
        """Штатная калибровка demo-модели: все таблицы экспортируются, provenance заполнен."""
        records, provenance = larch_valley.prepare(42)
        self.assertEqual(set(records), set(TABLES))
        self.assertTrue(all(provenance["model_checks"][i]["passed"]
                            for i in range(len(provenance["model_checks"]))))
        self.assertEqual(provenance["period"],
                         {"first_day": "2024-05-01", "last_day": "2026-06-14"})


if __name__ == "__main__":
    unittest.main()
