"""Unit-тесты платформы без базы: dashboard.yaml (схема и ссылки), каталог виджетов, манифест сценария."""
import copy
import json

import pytest

from neral_core import api, dashboard, pipeline, scenario, widgets

SCHEMA = json.loads(dashboard.SCHEMA.read_text())
DASH = {
    "title": "Тест",
    "metrics": {"sales": {"name": "Продажи", "value_unit": "rub", "yoy_kind": "growth", "yoy_unit": "pct"}},
    "filters": {"region": {"label": "Регион", "source": "dim_region", "value": "region_id", "text": "name"},
                "city": {"label": "Город", "source": "dim_city", "value": "city_id", "depends_on": ["region"]}},
    "views": {"main": {"label": "Главная", "hierarchy": "geo", "metrics": ["sales"], "filters": ["region", "city"],
                       "widgets": [{"type": "kpi_cards"}, {"type": "filters"}, {"type": "demo:funnel"}]}},
}


def test_valid_dashboard_has_no_errors():
    assert dashboard.validate(DASH, SCHEMA) == []
    assert dashboard.references(DASH, "demo") == []


def test_schema_reports_missing_field_wrong_enum_and_extra_field():
    d = copy.deepcopy(DASH)
    del d["metrics"]["sales"]["name"]
    d["metrics"]["sales"]["yoy_kind"] = "ratio"
    d["views"]["main"]["colour"] = "red"
    errs = " | ".join(dashboard.validate(d, SCHEMA))
    assert "нет обязательного поля 'name'" in errs
    assert "'ratio' не из" in errs
    assert "лишнее поле 'colour'" in errs


def test_schema_rejects_bad_widget_type_pattern():
    d = copy.deepcopy(DASH)
    d["views"]["main"]["widgets"] = [{"type": "Map View"}]
    assert any("не соответствует" in e for e in dashboard.validate(d, SCHEMA))


def test_references_catch_unknown_metric_filter_dependency_and_widgets():
    d = copy.deepcopy(DASH)
    d["views"]["main"]["metrics"].append("margin")
    d["views"]["main"]["filters"].append("sku")
    d["filters"]["city"]["depends_on"] = ["country"]
    d["views"]["main"]["widgets"] += [{"type": "sankey"}, {"type": "other:funnel"}]
    errs = " | ".join(dashboard.references(d, "demo"))
    for part in ("нет метрики 'margin'", "нет фильтра 'sku'", "нет фильтра 'country'", "нет виджета 'sankey'",
                 "виджет чужого сценария"):
        assert part in errs


def test_widgets_used_skips_scenario_widgets_and_collects_views():
    d = copy.deepcopy(DASH)
    d["views"]["second"] = copy.deepcopy(d["views"]["main"])
    assert widgets.used(d) == {"kpi_cards": ["main", "second"], "filters": ["main", "second"]}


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


def test_aurevia_dashboard_is_valid():
    s = scenario.load("aurevia")
    dash, res = dashboard.load(s.dir, s.id)
    assert res.passed, res.details
    assert list(dash["metrics"])[:2] == ["sell_out", "volume"]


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
