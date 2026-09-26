"""Unit-тесты платформы без базы: валидатор JSON Schema, dashboard.yaml (поля платформы, схема и проверка сценария),
манифест сценария (SQL-части, api, smoke)."""
import json

import pytest

from neral_core import api, dashboard, pipeline, scenario

SCHEMA = {
    "type": "object", "required": ["metrics"], "additionalProperties": False,
    "properties": {"metrics": {"type": "object", "additionalProperties": {"$ref": "#/$defs/metric"}},
                   "type": {"type": "string", "pattern": "^[a-z_]+$"}},
    "$defs": {"metric": {"type": "object", "required": ["name"],
                         "properties": {"name": {"type": "string"}, "kind": {"enum": ["growth", "delta"]}}}},
}


def test_validator_reports_missing_field_wrong_enum_extra_field_and_pattern():
    assert dashboard.validate({"metrics": {"s": {"name": "Продажи", "kind": "growth"}}}, SCHEMA) == []
    errs = " | ".join(dashboard.validate({"metrics": {"s": {"kind": "ratio"}}, "colour": "red", "type": "Map View"},
                                         SCHEMA))
    for part in ("нет обязательного поля 'name'", "'ratio' не из", "лишнее поле 'colour'", "не соответствует"):
        assert part in errs


def test_dashboard_needs_title_and_note_then_scenario_schema_and_check(tmp_path):
    (tmp_path / "dashboard.yaml").write_text("title: Демо\n")
    dash, res = dashboard.load(tmp_path)
    assert dash is None and "note" in res.details
    (tmp_path / "dashboard.yaml").write_text("title: Демо\nnote: демо-данные синтетические\nviews: {}\n")
    assert dashboard.load(tmp_path)[1].passed  # остальное платформе не нужно
    (tmp_path / "dashboard.schema.json").write_text(json.dumps({"type": "object", "required": ["metrics"]}))
    assert "metrics" in dashboard.load(tmp_path)[1].details
    (tmp_path / "dashboard.schema.json").unlink()
    dash, res = dashboard.load(tmp_path, lambda d: ["views: пусто"] if not d["views"] else [])
    assert dash is None and res.details == "views: пусто"


def test_scenario_schemas_come_from_id_and_id_is_validated(tmp_path, monkeypatch):
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "scenario.yaml").write_text("id: demo\ntitle: Демо\n")
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    s = scenario.load("demo")
    assert s.schemas == {"schema": "demo_raw", "staging_schema": "demo_raw_staging",
                         "mart_schema": "demo_mart", "mart_staging_schema": "demo_mart_staging"}
    assert s.slug == "demo"
    with pytest.raises(ValueError):
        scenario.load("Demo; DROP")


def test_sql_parts_come_from_manifest_in_order_and_missing_file_fails(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    (d / "sql").mkdir(parents=True)
    for f in ("b.sql", "a.sql"):
        (d / "sql" / f).write_text("SELECT 1;")
    (d / "scenario.yaml").write_text("id: demo\ntitle: Демо\nmarts: [sql/b.sql, sql/a.sql]\nfunctions: [sql/nope.sql]\n")
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    s = scenario.load("demo")
    assert [f.name for f in s.sql_files("marts")] == ["b.sql", "a.sql"]
    assert s.sql_files("checks_sql") == []
    with pytest.raises(FileNotFoundError, match="nope.sql"):
        s.sql_files("functions")
    assert not pipeline.manifest_check(s).passed


def test_api_spec_normalizes_and_reports_errors():
    ok, errs = api.spec({"api": {"summary": {"params": {"month": {"type": "string", "required": True}}},
                                 "plain": None}})
    assert not errs
    assert ok == {"summary": {"params": {"month": {"type": "string", "required": True}}, "cache": True},
                  "plain": {"params": {}, "cache": True}}
    _, errs = api.spec({"api": {"Bad-Name": {}, "f": {"params": {"x": {"type": "date"}}}, "g": {"sql": "x"},
                                "h": {"params": {"y": {"type": "string", "enum": "a"}}}}})
    assert len(errs) == 4
    assert api.spec({})[0] == {}


def test_smoke_samples_must_call_declared_functions():
    m = {"api": {"summary": {}}, "smoke": [{"fn": "summary", "params": {"period": "ytd"}, "name": "сводка"}]}
    assert api.smoke_samples(m) == (m["smoke"], [])
    assert api.smoke_samples({"api": {}, "smoke": [{"fn": "summary"}]})[1]
    assert api.smoke_samples({"api": {"f": {}}, "smoke": [{"fn": "f", "params": [1]}]})[1]

