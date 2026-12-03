"""Тесты данных и загрузки retail_small (без docker/БД) — открытый кейс ROMI, issue #8.

Проверяется техническая пригодность набора (структура, manifest, проверки,
загрузчик) и наличие намеренных бизнес-проблем качества. Единственной
методики и эталонных метрик нет: кандидат выбирает и обосновывает их сам.
Запуск: cd lab/gen && python3 -m unittest -v test_retail_small
"""

import csv
import tempfile
import unittest
from pathlib import Path

import generator
import loader
import schema
import verify
from schema import COLUMN_TYPES, DDL, TABLES


def read_tables(dataset_dir: Path) -> dict:
    return {name: verify._read_csv(dataset_dir / f"{name}.csv") for name in TABLES}


class GeneratorTest(unittest.TestCase):
    def test_reproducible_same_seed(self):
        a = generator.generate(7)
        b = generator.generate(7)
        self.assertEqual(a, b)

    def test_seeds_differ(self):
        a = generator.generate(1)
        b = generator.generate(2)
        self.assertNotEqual(a["raw_order"], b["raw_order"])
        self.assertNotEqual(a["raw_order_item"], b["raw_order_item"])

    def test_technical_integrity_on_generated_dataset(self):
        """Техническая целостность: сгенерированный набор проходит все открытые
        проверки содержимого и сверку manifest — намеренные бизнес-проблемы не
        являются порчей и не должны ловиться валидатором как случайная порча."""
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            verify.load_manifest(out)
            verify.verify_files(out, manifest)
            self.assertEqual(verify.preflight_checks(out, manifest), [])

    def test_intended_problems_present(self):
        """Намеренные проблемы качества есть в любом seed; их состав —
        данные кейса, не эталонные значения (в шаблон кандидата не выносить)."""
        for seed in (1, 2, 42):
            with self.subTest(seed=seed):
                a = generator.anomalies(generator.generate(seed))
                self.assertGreater(a["channel_naming_inconsistency"], 0, "нет несогласованных имён каналов")
                self.assertGreater(a["unknown_channel_orders"], 0, "нет заказов с неизвестным каналом")
                self.assertGreater(a["untracked_campaign_orders"], 0, "нет заказов без кампании")
                self.assertGreater(a["ad_duplicate_grain_rows"], 0, "нет дублей грейна рекламы")
                self.assertGreater(a["typo_ad_channels"], 0, "в рекламе нет «опечатанных» каналов")
                self.assertGreater(a["unlinked_refunds"], 0, "нет возвратов с разорванной ссылкой")
                self.assertGreater(a["cancelled_orders"], 0, "нет отменённых заказов")
                # реклама покрывает не все кампании заказов (органика без рекламы)
                ads = {r[2] for r in generator.generate(seed)["raw_ad_spend"]}
                self.assertNotIn(generator.UNTRACKED_CAMPAIGN, ads)

    def test_unlinked_refunds_counted_in_both_representations(self):
        """Разорванная ссылка возврата в памяти generate — None, в CSV — пустая
        строка (NULL); счётчик anomalies должен находить оба представления,
        а не только одно из них."""
        for seed in (1, 42):
            with self.subTest(seed=seed):
                tables = generator.generate(seed)
                refunds = tables["raw_refund"]
                none_n = sum(1 for r in refunds if r[1] is None)
                self.assertGreater(none_n, 0, "generate не дал разорванных ссылок (None)")
                a = generator.anomalies(tables)
                self.assertEqual(a["unlinked_refunds"], none_n)
                # CSV-представление того же набора: пустая строка вместо NULL,
                # без литерала «None»; счётчик по строкам CSV совпадает
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "ds"
                    generator.write_dataset(tables, out, seed)
                    csv_rows = read_tables(out)["raw_refund"]
                    self.assertTrue(all(r[1] != "None" for r in csv_rows))
                    self.assertEqual(sum(1 for r in csv_rows if r[1] == ""), none_n)
                    csv_tables = dict(tables)
                    csv_tables["raw_refund"] = csv_rows
                    self.assertEqual(
                        generator.anomalies(csv_tables)["unlinked_refunds"], none_n,
                    )


class ManifestTest(unittest.TestCase):
    def test_manifest_and_files(self):
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            self.assertEqual(manifest["case"], "retail_small")
            self.assertEqual(manifest["seed"], 11)
            self.assertEqual(set(manifest["tables"]), set(TABLES))
            verify.load_manifest(out)
            verify.verify_files(out, manifest)

    def test_verify_detects_tampered_file(self):
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            path = out / "raw_product.csv"
            rows = path.read_text().splitlines()
            path.write_text("\n".join(rows[:-1]) + "\n")  # удалили строку
            with self.assertRaises(ValueError):
                verify.verify_files(out, manifest)

    def test_verify_detects_leftover_of_other_seed(self):
        """Замена набора: файлы другого seed не проходят сверку с manifest."""
        with tempfile.TemporaryDirectory() as tmp:
            generator.write_dataset(generator.generate(1), Path(tmp) / "s1", 1)
            m2 = generator.write_dataset(generator.generate(2), Path(tmp) / "s2", 2)
            with self.assertRaises(ValueError):
                verify.verify_files(Path(tmp) / "s1", m2)

    def test_preflight_detects_bad_refund_link(self):
        """Левый (непустой и не из заказов) order_id возврата — порча, не
        контрактная проблема: открытая проверка ссылочности падает."""
        tables = generator.generate(11)
        tables["raw_refund"].append(["999001", "424242", "2026-10-15 00:00:00", "10.00", "defect"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            problems = verify.preflight_checks(out, manifest)
            self.assertTrue(any("raw_refund" in p for p in problems), problems)

    def test_preflight_detects_duplicate_order_key(self):
        tables = generator.generate(11)
        tables["raw_order"].append(list(tables["raw_order"][0]))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            problems = verify.preflight_checks(out, manifest)
            self.assertTrue(any("raw_order: дубли ключа" in p for p in problems), problems)

    def test_preflight_detects_bad_value_format(self):
        """CSV с подправленным manifest: битый формат ловится до разрушения."""
        tables = generator.generate(11)
        tables["raw_order"][0][5] = "2026/10/01 12:00"  # не формат DateTime
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            problems = verify.preflight_checks(out, manifest)
            self.assertTrue(any("не проходят разбор контракта" in p for p in problems), problems)

    def test_preflight_detects_uint_and_decimal_violations(self):
        """Отрицательный/переполненный UInt, NaN и 3+ знака Decimal ловятся
        preflight — до TRUNCATE, ноль команд в БД."""
        cases = [
            ("raw_order_item", 3, "-5"),                       # отрицательный UInt16
            ("raw_order_item", 3, "99999"),                    # переполнение UInt16
            ("raw_payment", 3, "NaN"),                         # не число
            ("raw_payment", 3, "1.234"),                       # 3 знака после запятой
            ("raw_payment", 3, "99999999999.00"),              # переполнение целой части Decimal(12,2)
            ("raw_payment", 3, ""),                            # пустая строка в не-Nullable колонке
            ("raw_order_item", 4, "2026-10-01"),               # Decimal вместо цены
        ]
        for table, col, value in cases:
            with self.subTest(table=table, col=col, value=value):
                tables = generator.generate(11)
                tables[table][0][col] = value
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "seed_11"
                    manifest = generator.write_dataset(tables, out, 11)
                    problems = verify.preflight_checks(out, manifest)
                    self.assertTrue(problems, "нарушение формата не поймано")
                    fake = LoaderTest()._fake_client()
                    with self.assertRaises(ValueError):
                        loader.load_dataset(fake, out, "retail")
                    self.assertEqual(fake.executed, [], "команды в БД не должны уходить")

    def test_preflight_detects_wrong_column_count(self):
        """Число колонок строки проверяется явно тем же разбором schema.read_row."""
        tables = generator.generate(11)
        tables["raw_payment"][0].append("лишняя")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            problems = verify.preflight_checks(out, manifest)
            self.assertTrue(any("колонок" in p for p in problems), problems)


class SchemaParseTest(unittest.TestCase):
    """Узкие проверки schema.parse_column."""

    def test_decimal_rejects_integer_overflow(self):
        # Decimal(12, 2): максимум 10 знаков целой части
        schema.parse_column("Decimal(12, 2)", "9999999999.99")
        with self.assertRaises(ValueError):
            schema.parse_column("Decimal(12, 2)", "10000000000.00")

    def test_datetime_requires_exact_format(self):
        # strptime принимает однозначные месяц/день — контракт требует ровно
        # «YYYY-MM-DD HH:MM:SS», остальные варианты отклоняются
        schema.parse_column("DateTime", "2026-10-01 09:05:03")
        for bad in ("2026-1-01 09:05:03", "2026-10-1 09:05:03", "2026-10-01T09:05:03",
                    "26-10-01 09:05:03", "2026-10-01 9:05:03"):
            with self.assertRaises(ValueError):
                schema.parse_column("DateTime", bad)


class LoaderTest(unittest.TestCase):
    """Fake-клиент моделирует состояние таблиц ClickHouse (execute)."""

    def _fake_client(self):
        class FakeClient:
            """Минимальная модель состояния: TRUNCATE опустошает, INSERT пишет."""

            def __init__(self):
                self.executed = []
                self.tables = {}
                self.fail_next = None
                self.describe = {}  # «уже существующие» таблицы: имя → ответ DESCRIBE

            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if self.fail_next:
                    cmd, t = self.fail_next
                    if sql.startswith(cmd) and f"{t}" in sql:
                        self.fail_next = None
                        raise RuntimeError(f"fake: сбой на {sql}")
                if sql.startswith("CREATE TABLE IF NOT EXISTS "):
                    table = sql.split()[5]  # CREATE TABLE IF NOT EXISTS <имя> (...)
                    self.tables.setdefault(table, [])
                elif sql.startswith("TRUNCATE TABLE "):
                    self.tables[sql.split()[-1]] = []
                elif sql.startswith("INSERT INTO "):
                    table = sql.split()[2]
                    self.tables.setdefault(table, [])
                    self.tables[table].extend(params)
                elif sql.startswith("SELECT count() FROM "):
                    return [[len(self.tables.get(sql.split()[-1], []))]]
                elif sql.startswith("SHOW TABLES FROM "):
                    like = sql.split("LIKE '")[1].rstrip("'")
                    # в fake ключи tables — «db.table», SHOW возвращает имя без базы
                    return [[t] for t in self.tables if t.split(".")[-1] == like]
                elif sql.startswith("DESCRIBE TABLE "):
                    table = sql.split()[2]
                    preset = self.describe.get(table)
                    if preset is not None:
                        return preset
                    cols = COLUMN_TYPES[table.split(".")[1]]
                    return [[c, t] for c, t in cols]

            def count(self, table):
                return len(self.tables.get(table, []))

        return FakeClient()

    def test_quote_ident(self):
        self.assertEqual(loader._quote_ident("retail"), "retail")
        with self.assertRaises(ValueError):
            loader._quote_ident("retail; DROP TABLE x")
        with self.assertRaises(ValueError):
            loader._quote_ident("1bad")

    def test_load_dataset_replaces_via_fake(self):
        # ситуация «в базе уже есть данные»: таблицы созданы и не пусты до загрузки
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            fake = self._fake_client()
            fake.tables["retail.raw_order"] = [["старая", "строка"]]
            summary = loader.load_dataset(fake, out, "retail")
            sqls = [s for s, _ in fake.executed]
            self.assertIn("CREATE DATABASE IF NOT EXISTS retail", sqls)
            truncates = [i for i, s in enumerate(sqls) if s.startswith("TRUNCATE TABLE")]
            inserts = [i for i, s in enumerate(sqls) if s.startswith("INSERT INTO")]
            counts_sel = [i for i, s in enumerate(sqls) if s == "SELECT count() FROM retail.raw_order"]
            self.assertEqual(len(truncates), len(TABLES))
            self.assertEqual(len(inserts), len(TABLES))
            self.assertEqual(len(counts_sel), 2)  # пустость и финальная сверка
            # замена только после проверок: TRUNCATE позже любого CREATE TABLE
            creates = [i for i, s in enumerate(sqls) if s.startswith("CREATE TABLE")]
            self.assertLess(max(creates), min(truncates))
            # первый count() после TRUNCATE вернул 0: остатки предыдущего
            # набора удалены — иначе сработал бы RuntimeError до INSERT
            first_insert = next(i for i, s in enumerate(sqls) if s.startswith("INSERT INTO"))
            self.assertIn("TRUNCATE TABLE retail.raw_order", sqls[:first_insert])
            self.assertEqual(fake.count("retail.raw_order"), manifest["tables"]["raw_order"]["rows"])
            self.assertEqual(summary["manifest"], manifest)
            self.assertEqual(
                summary["counts"],
                {n: manifest["tables"][n]["rows"] for n in TABLES},
            )

    def test_seed1_then_seed2_without_leftovers(self):
        """Контракт заменяемого raw: seed 1 → seed 2 в ту же базу без остатков."""
        with tempfile.TemporaryDirectory() as tmp:
            m1 = generator.write_dataset(generator.generate(1), Path(tmp) / "s1", 1)
            m2 = generator.write_dataset(generator.generate(2), Path(tmp) / "s2", 2)
            fake = self._fake_client()
            loader.load_dataset(fake, Path(tmp) / "s1", "retail")
            first = fake.count("retail.raw_order")
            self.assertEqual(first, m1["tables"]["raw_order"]["rows"])
            loader.load_dataset(fake, Path(tmp) / "s2", "retail")
            self.assertEqual(fake.count("retail.raw_order"), m2["tables"]["raw_order"]["rows"])
            total2 = sum(fake.count(f"retail.{n}") for n in TABLES)
            self.assertEqual(total2, sum(t["rows"] for t in m2["tables"].values()))

    def test_empty_check_catches_leftover_rows(self):
        """Если после TRUNCATE в таблице остались строки, загрузка падает
        с явной ошибкой до записи в затронутую таблицу; прочие таблицы к этому
        моменту уже заменены (частичное состояние названо в сообщении ошибки)."""
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            generator.write_dataset(tables, out, 11)
            fake = self._fake_client()
            fake.tables["retail.raw_order"] = [["остаток", "старого", "набора"]]
            original_execute = fake.execute

            def buggy_truncate(sql, params=None):
                # имитация неисправного клиента: TRUNCATE raw_order не сработал
                if not sql.startswith("TRUNCATE TABLE retail.raw_order"):
                    return original_execute(sql, params)

            fake.execute = buggy_truncate
            with self.assertRaises(RuntimeError):
                loader.load_dataset(fake, out, "retail")
            order_inserts = [s for s, _ in fake.executed if s.startswith("INSERT INTO retail.raw_order")]
            self.assertEqual(order_inserts, [], "в затронутую таблицу вставок нет")
            self.assertEqual(fake.count("retail.raw_order"), 1)  # остался только «остаток»

    def test_load_dataset_refuses_broken_dataset(self):
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            generator.write_dataset(tables, out, 11)
            p = out / "raw_order.csv"
            with open(p, "a", newline="") as f:
                csv.writer(f).writerow(["9999", "1", "web", "brand_core", "completed",
                                        "2026-10-05 00:00:00", "2026-10-06 00:00:00"])
            fake = self._fake_client()
            with self.assertRaises(ValueError):
                loader.load_dataset(fake, out, "retail")
            self.assertEqual(fake.executed, [], "при отказе команды в БД не уходят")

    def test_db_failure_after_truncate_leaves_no_new_rows(self):
        """Сбой INSERT после разрушения: raw частично заменён, ни одна строка
        нового набора не вставлена в отказавшую таблицу; ошибка явная."""
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            generator.write_dataset(tables, out, 11)
            fake = self._fake_client()
            fake.fail_next = ("INSERT INTO", "retail.raw_payment")
            with self.assertRaises(RuntimeError):
                loader.load_dataset(fake, out, "retail")
            self.assertEqual(fake.count("retail.raw_payment"), 0)
            self.assertGreater(fake.count("retail.raw_customer"), 0)
            self.assertGreater(fake.count("retail.raw_product"), 0)

    def test_schema_mismatch_aborts_before_truncate(self):
        """Существующая таблица с другой схемой — отказ до любого TRUNCATE,
        данные не обнуляются. Fake моделирует CREATE IF NOT EXISTS как
        сохранение существующей схемы и DESCRIBE TABLE по ней."""
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            generator.write_dataset(tables, out, 11)
            fake = self._fake_client()
            fake.describe = {
                # в базе уже есть raw_payment другой структуры (старый контракт)
                "retail.raw_payment": [["payment_id", "UInt32"], ["order_id", "UInt32"]],
            }
            fake.tables["retail.raw_payment"] = [["старые", "данные"]]
            with self.assertRaises(RuntimeError):
                loader.load_dataset(fake, out, "retail")
            sqls = [s for s, _ in fake.executed]
            self.assertNotIn("TRUNCATE TABLE retail.raw_payment", sqls)
            self.assertEqual(
                fake.count("retail.raw_payment"), 1,
                "существующие данные не должны обнуляться",
            )
            self.assertFalse(any(s.startswith("INSERT") for s in sqls))

    def test_schema_complete(self):
        self.assertEqual(set(DDL), set(TABLES))


if __name__ == "__main__":
    unittest.main()
