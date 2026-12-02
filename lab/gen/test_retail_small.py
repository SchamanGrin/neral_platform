"""Unit-тесты генератора, manifest, проверок и метрик retail_small (без docker/БД).

Запуск: cd lab/gen && python3 -m unittest -v test_retail_small
"""

import csv
import tempfile
import unittest
from pathlib import Path

import generator
import loader
import metrics
import verify
from schema import DDL, TABLES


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

    def test_anomalies_present(self):
        tables = generator.generate(1)
        statuses = {r[4] for r in tables["raw_order"]}
        self.assertIn("cancelled", statuses)
        refund_order_ids = {r[1] for r in tables["raw_refund"]}
        self.assertTrue(
            any(v in ("", None) for v in refund_order_ids),
            "нет возвратов с разорванной ссылкой",
        )
        campaigns_orders = {r[3] for r in tables["raw_order"]}
        campaigns_ads = {r[2] for r in tables["raw_ad_spend"]}
        self.assertTrue(campaigns_orders <= campaigns_ads)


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
        tables = generator.generate(11)
        tables["raw_refund"].append(["999001", "424242", "2026-10-15 00:00:00", "10.00", "defect"])
        manifest_counts = len(tables["raw_refund"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            problems = verify.preflight_checks(out, manifest)
            self.assertTrue(any("raw_refund" in p for p in problems), problems)


class MetricsTest(unittest.TestCase):
    """Мини-набор с ручным расчётом ожидаемых значений."""

    def _mini_tables(self):
        first, mid, last = "2026-10-01", "2026-10-02", "2026-10-03"
        return {
            "raw_customer": [["1", "Москва", "retail", "2026-01-01"]],
            "raw_product": [
                ["1", "одежда", "Aurora", "4.00"],
                ["2", "обувь", "Delta", "2.00"],
                ["3", "аксессуары", "Erid", "50.00"],
            ],
            "raw_order": [
                ["101", "1", "web", "brand_core", "completed", f"{first} 12:00:00", f"{first} 12:05:00"],
                ["102", "1", "web", "brand_core", "cancelled", f"{mid} 12:00:00", ""],
                ["103", "1", "web", "brand_core", "completed", f"{mid} 13:00:00", f"{mid} 13:05:00"],
            ],
            "raw_order_item": [
                ["101", "1", "1", "2", "10.00", "20"],   # 16.00, cogs 8.00
                ["101", "2", "2", "1", "5.55", "0"],     # 5.55, cogs 2.00
                ["102", "1", "3", "1", "100.00", "0"],   # отменён — не в выручке
                ["103", "1", "3", "3", "100.00", "0"],   # 300.00, cogs 150.00
            ],
            "raw_payment": [
                ["101", "101", f"{first} 12:05:00", "21.55", "card"],
                ["103", "103", f"{mid} 13:05:00", "300.00", "cash"],
            ],
            "raw_refund": [
                ["90001", "101", f"{mid} 10:00:00", "5.55", "defect"],   # связанный
                ["90002", "", f"{last} 10:00:00", "30.00", "changed_mind"],  # разорванный
            ],
            "raw_ad_spend": [
                [first, "web", "brand_core", "100.00"],
                [mid, "web", "brand_core", "50.00"],
            ],
        }

    def test_metrics_on_mini_dataset(self):
        t = self._mini_tables()
        r = metrics.compute_metrics(t, "2026-10-01", "2026-10-31")
        dec = metrics.DEC
        self.assertEqual(r["gross_revenue"], dec("321.55"))   # 16.00 + 5.55 + 300.00; отменённый 100.00 — нет
        self.assertEqual(r["refunds"], dec("35.55"))          # 5.55 связанный + 30.00 разорванный
        self.assertEqual(r["net_revenue"], dec("286.00"))     # 321.55 − 35.55
        self.assertEqual(r["completed_orders"], 2)
        self.assertEqual(r["aov"], dec("143.00"))
        self.assertEqual(r["cogs"], dec("160.00"))
        self.assertEqual(r["gross_profit"], dec("126.00"))
        self.assertEqual(round(float(r["gross_margin"]), 6), round(126.0 / 286.0, 6))
        self.assertEqual(r["ad_spend"], dec("150.00"))
        self.assertEqual(r["roas"], (dec("286.00") / dec("150.00")).quantize(metrics.DEC("0.0001")))
        self.assertEqual(r["payments_sum_check"], dec("321.55"))

    def test_zero_denominators(self):
        t = self._mini_tables()
        # нет рекламы в периоде: ad=0 → ROAS None
        t2 = {**t, "raw_ad_spend": [["2026-10-05", "web", "brand_core", "10.00"]]}
        r2 = metrics.compute_metrics(t2, "2026-10-01", "2026-10-03")
        self.assertIsNone(r2["roas"])
        # нет завершённых заказов → AOV None
        t3 = {**t, "raw_order": [t["raw_order"][1]]}
        r3 = metrics.compute_metrics(t3, "2026-10-01", "2026-10-31")
        self.assertEqual(r3["completed_orders"], 0)
        self.assertIsNone(r3["aov"])

    def test_period_filter(self):
        t = self._mini_tables()
        r = metrics.compute_metrics(t, "2026-10-02", "2026-10-03")
        # заказ 101 (день 1) вне периода, заказ 103 (день 2) внутри;
        # возвраты относятся к дню 1 (связанный — по владельцу, разорванный —
        # по fallback к самому раннему оплаченному) и потому тоже вне периода
        self.assertEqual(r["gross_revenue"], metrics.DEC("300.00"))
        self.assertEqual(r["refunds"], metrics.DEC("0"))
        self.assertEqual(r["completed_orders"], 1)
        self.assertEqual(r["ad_spend"], metrics.DEC("50.00"))


class LoaderTest(unittest.TestCase):
    """Fake-клиент проверяет порядок команд, не живой ClickHouse."""

    def _fake_client(self):
        class FakeClient:
            def __init__(self):
                self.executed = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))

        return FakeClient()

    def test_quote_ident(self):
        self.assertEqual(loader._quote_ident("retail"), "retail")
        with self.assertRaises(ValueError):
            loader._quote_ident("retail; DROP TABLE x")
        with self.assertRaises(ValueError):
            loader._quote_ident("1bad")

    def test_load_dataset_replaces_via_fake(self):
        tables = generator.generate(11)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "seed_11"
            manifest = generator.write_dataset(tables, out, 11)
            fake = self._fake_client()
            summary = loader.load_dataset(fake, out, "retail")
            sqls = [s for s, _ in fake.executed]
            self.assertIn("CREATE DATABASE IF NOT EXISTS retail", sqls)
            deletes = [i for i, s in enumerate(sqls) if s.endswith("DELETE WHERE 1")]
            inserts = [i for i, s in enumerate(sqls) if s.startswith("INSERT INTO")]
            self.assertEqual(len(deletes), len(TABLES))
            self.assertEqual(len(inserts), len(TABLES))
            # замена только после проверок: DELETE позже любого CREATE TABLE
            creates = [i for i, s in enumerate(sqls) if s.startswith("CREATE TABLE")]
            self.assertLess(max(creates), min(deletes))
            self.assertEqual(summary["manifest"], manifest)
            self.assertEqual(
                summary["counts"],
                {n: manifest["tables"][n]["rows"] for n in TABLES},
            )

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

    def test_schema_complete(self):
        self.assertEqual(set(DDL), set(TABLES))


if __name__ == "__main__":
    unittest.main()
