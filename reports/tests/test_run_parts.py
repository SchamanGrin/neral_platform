"""Модульные тесты вехи 2: расчёты стандартных тулов, проверки F7, форматирование, канонизация, конфиг."""

import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from neral_reports import calc, canon, checks, config, fmt

META = {"period_col": "p", "value_col": "v", "unit": {"unit": None, "format": {}}, "tolerance": 1e-9}


def rows(*data):
    return [{"p": p, "e": e, "v": Decimal(str(v)), "w": Decimal(str(w)), "a": Decimal(str(a)), "b": Decimal(str(b))}
            for p, e, v, w, a, b in data]


def facts(res):
    return {f["key"]: f["value"] for f in res.items}


class Calc(unittest.TestCase):
    def test_das_gupta_kitagawa(self):
        """Das Gupta 1993, пример 5.1 в виде двух групп: структура + ставка = Δ без остатка (свойство полноты)."""
        r = rows(("t0", "x", 30, 10, 0, 0), ("t0", "y", 80, 40, 0, 0), ("t1", "x", 60, 15, 0, 0), ("t1", "y", 90, 45, 0, 0))
        f = facts(calc.decompose(r, {"method": "kitagawa", "by": "e", "weight_col": "w", "current": "t1",
                                     "previous": "t0"}, META))
        self.assertAlmostEqual(f["mix"] + f["rate"], f["delta"], places=12)

    def test_additive_compensating(self):
        r = rows(("t0", "x", 100, 1, 0, 0), ("t0", "y", 50, 1, 0, 0), ("t1", "x", 110, 1, 0, 0), ("t1", "y", 40, 1, 0, 0))
        f = facts(calc.decompose(r, {"method": "additive", "by": "e", "current": "t1", "previous": "t0"}, META))
        self.assertEqual((f["delta"], f["contrib.x"], f["contrib.y"]), (0, 10, -10))
        self.assertIsNone(f["share.x"])

    def test_lmdi_identity_and_zeros(self):
        r = rows(("t0", "x", 0, 0, 10, 10), ("t1", "x", 0, 0, 11, 12), ("t0", "y", 0, 0, 5, 10), ("t1", "y", 0, 0, 0, 0))
        f = facts(calc.decompose(r, {"method": "lmdi", "by": "e", "factors": ["a", "b"], "current": "t1",
                                     "previous": "t0"}, META))
        self.assertAlmostEqual(f["effect.a"] + f["effect.b"], f["delta"], places=9)
        r2 = rows(("t0", "y", 0, 0, 5, 10), ("t1", "y", 0, 0, 0, 0))
        f2 = facts(calc.decompose(r2, {"method": "lmdi", "by": "e", "factors": ["a", "b"], "current": "t1",
                                       "previous": "t0"}, META))
        self.assertAlmostEqual(f2["effect.a"], -25)
        self.assertAlmostEqual(f2["effect.b"], -25)

    def test_lmdi_sign_change(self):
        r = rows(("t0", "x", 0, 0, 5, 10), ("t1", "x", 0, 0, -5, 10))
        with self.assertRaises(calc.ToolError):
            calc.decompose(r, {"method": "lmdi", "by": "e", "factors": ["a", "b"], "current": "t1", "previous": "t0"},
                           META)

    def test_compare_empty_and_zero_base(self):
        f = facts(calc.compare([], {"current": "t1", "previous": "t0"}, META))
        self.assertTrue(all(f[k] is None for k in ("current", "previous", "delta", "delta_pct")))
        f = facts(calc.compare(rows(("t0", "x", 0, 0, 0, 0), ("t1", "x", 10, 0, 0, 0)),
                               {"current": "t1", "previous": "t0"}, META))
        self.assertEqual(f["delta"], 10)
        self.assertIsNone(f["delta_pct"])

    def test_trend(self):
        r = [{"p": f"m{i}", "v": Decimal(v)} for i, v in enumerate([10, 20, 40, 80])]
        f = facts(calc.trend(r, {}, META))
        self.assertEqual(f["direction"], "up")
        self.assertGreater(f["acceleration"], 0)


CLAIMS = {"fields": {"direction": {"values": ["up", "down", "flat"]},
                     "share": {"buckets": {">=50%": [0.5, 1.01], "<50%": [0, 0.5]}}},
          "kinds": {"change": {"causal": False, "predicates": [{"sign": {"fact": 0, "field": "direction"}}]}},
          "rules": {"grow": {"predicates": [{"sign": {"fact": 0, "equals": "up"}}]},
                    "fall": {"predicates": [{"sign": {"fact": 0, "equals": "down"}}]}},
          "causal_lexicon": ["из-за"]}
F = {"f_a": {"id": "f_a", "value": 5}}


def answer(text, direction="up", rule=None, kind="change"):
    return {"claims": [{"direction": direction, "share": None, "kind": kind, "fact_ids": ["f_a"], "rule": rule}],
            "sections": [{"slot": "s", "paragraphs": [{"text": text, "claims": [0]}]}]}


class Checks(unittest.TestCase):
    def run_checks(self, a):
        return {c["check"] for c in checks.run(a, F, CLAIMS, ["s"], ["s"], {"allow_numbers": []}, [])}

    def test_clean(self):
        self.assertEqual(self.run_checks(answer("Рост на {{f_a}}.")), set())

    def test_each_failure(self):
        self.assertIn("bare_number", self.run_checks(answer("Рост на 1 234,5 рубля.")))
        self.assertIn("unknown_fact", self.run_checks(answer("Рост на {{f_zzz}}.")))
        self.assertIn("claim_predicate", self.run_checks(answer("Падение {{f_a}}.", direction="down")))
        self.assertIn("rule", self.run_checks(answer("Рост {{f_a}}.", rule="fall")))
        self.assertIn("causal_lexicon", self.run_checks(answer("Рост из-за сезона {{f_a}}.")))
        self.assertIn("form", self.run_checks({"claims": []}))

    def test_empty_field_message_and_needs(self):
        # пустое поле, которого требует тип, — понятная причина для повтора модели, не «корзина None»
        kind = {"predicates": [{"sign": {"fact": 0, "field": "direction"}}, {"share_bucket": {"fact": 1, "field": "share"}}]}
        claim = {"direction": None, "share": None}
        facts = [{"id": "f_a", "value": 5}, {"id": "f_b", "value": 0.3}]
        ok, why = checks.predicate("sign", kind["predicates"][0]["sign"], claim, facts, CLAIMS["fields"])
        self.assertFalse(ok)
        self.assertIn("поле direction не заполнено", why)
        ok, why = checks.predicate("share_bucket", kind["predicates"][1]["share_bucket"], claim, facts, CLAIMS["fields"])
        self.assertFalse(ok)
        self.assertIn("поле share не заполнено", why)
        needs = checks.needs(kind)
        self.assertEqual(len(needs), 2)
        self.assertIn("fact_ids[1]", needs[1])
        self.assertIn("share", needs[1])


class Format(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(fmt.fact({"value": 1234567, "unit": "rub"}), "1 234 567 ₽")
        self.assertEqual(fmt.fact({"value": -0.1428, "unit": "ratio"}), "−14,3 %")
        self.assertEqual(fmt.fact({"value": None}), "—")


class Canon(unittest.TestCase):
    def test_roundtrip_and_hash(self):
        v = canon.encode(Decimal("10.500"))
        self.assertEqual(v, {"$dec": "10.5"})
        self.assertEqual(canon.decode(v), Decimal("10.5"))
        self.assertEqual(canon.encode(Decimal("-0")), {"$dec": "0"})
        self.assertEqual(canon.sha256({"b": 1, "a": 2}), canon.sha256({"a": 2, "b": 1}))


class Config(unittest.TestCase):
    def test_dotenv_and_priority(self):
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env").write_text("LLM_TIMEOUT_S=7\nLLM_API_KEY='k-dotenv'\n")
            os.chdir(d)
            try:
                os.environ["LLM_API_KEY"] = "k-env"
                c = config.Config(config.environ())
                self.assertEqual((c.timeout, c.api_key), (7.0, "k-env"))
            finally:
                os.environ.pop("LLM_API_KEY", None)
                os.chdir(old)

    def test_timeout_required(self):
        with self.assertRaises(config.ConfigError):
            config.Config({"LLM_API_KEY": "x"})


if __name__ == "__main__":
    unittest.main()
