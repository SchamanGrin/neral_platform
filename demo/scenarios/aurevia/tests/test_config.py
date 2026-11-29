"""dashboard.yaml Ауревии: схема сценария и проверка ссылок и настроек виджетов (page_checks.validate_config)."""
import copy

import yaml

from neral_core import dashboard, scenario
from scenarios.aurevia.generator import page_checks


def test_aurevia_dashboard_is_valid():
    s = scenario.load("aurevia")
    dash, res = dashboard.load(s.dir, page_checks.validate_config)
    assert res.passed, res.details
    assert list(dash["metrics"])[:2] == ["sell_out", "volume"]


def test_references_catch_unknown_metric_filter_dependency_widget_and_setting():
    d = copy.deepcopy(yaml.safe_load((scenario.load("aurevia").dir / "dashboard.yaml").read_text()))
    v = d["views"]["cd"]
    v["metrics"].append("margin")
    v["filters"].append("region")
    d["filters"]["sku"]["depends_on"] = ["country"]
    v["widgets"] += [{"type": "sankey"}, {"type": "map", "colour": "red"}, {"type": "table", "filter_path": ["zone"]}]
    errs = " | ".join(page_checks.validate_config(d))
    for part in ("нет метрики 'margin'", "нет фильтра 'region'", "нет фильтра 'country'", "нет виджета 'sankey'",
                 "лишнее поле 'colour'", "filter_path: нет фильтра 'zone'"):
        assert part in errs
