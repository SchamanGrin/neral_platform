"""Модульные тесты вехи 1: схемы тулов, запросы, построенный SQL, наследование, YAML, пределы strict."""

import json
import tempfile
import typing
import unittest
from pathlib import Path

from neral_reports import defaults, queries, sqlbuild, toolschema, writeschema
from neral_reports.package import load_package, merge, resolved
from neral_reports.yamlio import load


class ToolSchema(unittest.TestCase):
    def test_strict_form(self):
        def t(q, seg: str, n: int = 5, kind: typing.Literal["a", "b"] = "a", items: list[float] | None = None):
            """Считает что-то.

            Args:
                seg: сегмент.
                n: сколько.
            """
        s = toolschema.build(t)
        p = s["parameters"]
        self.assertEqual(s["description"], "Считает что-то.")
        self.assertEqual(p["required"], ["seg", "n", "kind", "items"])
        self.assertFalse(p["additionalProperties"])
        self.assertEqual(p["properties"]["seg"], {"type": "string", "description": "сегмент."})
        self.assertEqual(p["properties"]["n"]["type"], ["integer", "null"])
        self.assertEqual(p["properties"]["kind"]["anyOf"], [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}])
        self.assertEqual(p["properties"]["items"]["items"], {"type": "number"})

    def test_unsupported(self):
        def t(q, value: complex):
            """x"""
        with self.assertRaisesRegex(toolschema.ToolSchemaError, "complex"):
            toolschema.build(t)


class Queries(unittest.TestCase):
    def test_parse_and_params(self):
        qs, errs = queries.parse("-- name: a\nSELECT x::text FROM t WHERE k = :scope_k AND s = ':no' AND v = :v;\n"
                                 "-- name: b\nSELECT 1\n")
        self.assertEqual(errs, [])
        self.assertEqual(qs["a"].params, ["scope_k", "v"])
        self.assertIn("%(scope_k)s", queries.to_server(qs["a"].text, qs["a"].params))
        self.assertIn("x::text", queries.to_server(qs["a"].text, qs["a"].params))

    def test_errors(self):
        _, errs = queries.parse("SELECT 1\n-- name: a\n\n-- name: a\nSELECT 2")
        self.assertEqual(len(errs), 2)


DS = {"datasets": [{"name": "s", "source": "data.s", "fields": [
    {"name": "period", "expression": "period"}, {"name": "seg", "expression": "seg"},
    {"name": "tenant", "expression": "tenant"}]}],
      "metrics": [{"name": "amount", "expression": "sum(amount)"}], "period": "period",
      "scope": {"scope_tenant": "tenant"}}


class SqlBuild(unittest.TestCase):
    def test_build(self):
        b = sqlbuild.build(DS, "amount", ["seg"], {"seg": "x"}, scope_params=["scope_tenant"])
        self.assertTrue(b["name"].startswith("auto:"))
        self.assertIn("FROM data.s", b["text"])
        self.assertIn("tenant = :scope_tenant", b["text"])
        self.assertIn("seg = :f_seg", b["text"])
        self.assertEqual(b["params"], ["scope_tenant", "f_seg", "p_current", "p_previous"])
        self.assertEqual(b, sqlbuild.build(DS, "amount", ["seg"], {"seg": "y"}, scope_params=["scope_tenant"]))

    def test_unknown(self):
        with self.assertRaisesRegex(sqlbuild.BuildError, "nope"):
            sqlbuild.build(DS, "amount", ["nope"])
        with self.assertRaisesRegex(sqlbuild.BuildError, "scope_x"):
            sqlbuild.build(DS, "amount", scope_params=["scope_x"])


class Extends(unittest.TestCase):
    def test_merge(self):
        self.assertEqual(merge({"a": {"b": 1, "c": 2}, "l": [1, 2]}, {"a": {"c": None, "d": 3}, "l": [9]}),
                         {"a": {"b": 1, "d": 3}, "l": [9]})

    def test_chain_and_origin(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, "a"), Path(d, "b")
            a.mkdir(), b.mkdir()
            (a / "report.yaml").write_text(json.dumps({"id": "a", "title": "A", "x": {"y": 1}}))
            (a / "dataset.yaml").write_text(json.dumps({"datasets": []}))
            (b / "report.yaml").write_text(json.dumps({"extends": "../a/report.yaml", "title": "B"}))
            (b / "dataset.yaml").write_text(json.dumps({"extends": "../a/dataset.yaml"}))
            for p in (a, b):
                (p / "methodology.md").write_text("m")
            pkg = load_package(b)
            self.assertEqual(pkg.report, {"id": "a", "title": "B", "x": {"y": 1}})
            self.assertTrue(pkg.file_of("report.yaml", ("x", "y")).endswith("a/report.yaml"))
            self.assertTrue(pkg.file_of("report.yaml", ("title",)).endswith("b/report.yaml"))
            h1 = pkg.hash()
            (a / "dataset.yaml").write_text(json.dumps({"datasets": [], "ai_context": "z"}))
            self.assertNotEqual(h1, load_package(b).hash())

    def test_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, "a"), Path(d, "b")
            a.mkdir(), b.mkdir()
            (a / "report.yaml").write_text(json.dumps({"extends": "../b/report.yaml"}))
            (b / "report.yaml").write_text(json.dumps({"extends": "../a/report.yaml"}))
            for p in (a, b):
                (p / "dataset.yaml").write_text("{}")
                (p / "methodology.md").write_text("m")
            self.assertIn("extends_cycle", [i.code for i in load_package(b).issues])


class Defaults(unittest.TestCase):
    def test_presets_and_layout(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "report.yaml").write_text(json.dumps({"claims": {"kinds": {"d": {"$preset": "driver"}}}}))
            (p / "dataset.yaml").write_text("{}")
            (p / "methodology.md").write_text("m")
            r = resolved(load_package(p))
            self.assertEqual(r["claims"]["kinds"]["d"]["predicates"], defaults.KIND_PRESETS["driver"]["predicates"])
            self.assertIn("direction", r["claims"]["fields"])
            self.assertEqual([s["slot"] for s in r["layout"]["sections"]], ["summary", "details", "calc", "method"])
            self.assertEqual(r["steps"], defaults.STEPS)


class Yaml(unittest.TestCase):
    def test_yaml12_floats(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("a: 1e-09\nb: 2026-02\nc: 007\n")
        self.assertEqual(load(Path(f.name)), {"a": 1e-09, "b": "2026-02", "c": 7})


class StrictLimits(unittest.TestCase):
    def test_limits(self):
        c = {"fields": {"big": {"values": [f"v{i}" for i in range(1001)]},
                        "wide": {"values": [f"w{i:03d}" + "я" * 60 for i in range(300)]},
                        "ok": {"values": ["a", "b"]}}, "kinds": {"k": {}}, "rules": {}}
        paths = [p for p, _ in writeschema.limit_issues(c, ["s"])]
        self.assertIn(("claims", "fields", "big", "values"), paths)
        self.assertIn(("claims", "fields", "wide", "values"), paths)
        self.assertNotIn(("claims", "fields", "ok", "values"), paths)

    def test_schema_shape(self):
        s = writeschema.build({"fields": {"direction": defaults.DIRECTION}, "kinds": {"change": {}}, "rules": {}},
                              ["summary"])
        claim = s["properties"]["claims"]["items"]
        self.assertEqual(set(claim["required"]), {"direction", "kind", "fact_ids", "rule"})
        self.assertFalse(claim["additionalProperties"])
        # у пакета нет правил: пустой enum strict-режим провайдера отвергает — поле только null
        self.assertEqual(claim["properties"]["rule"], {"type": "null"})


if __name__ == "__main__":
    unittest.main()
