"""Unit-тесты модели Larch Valley: календарь сезонов, детерминизм, сюжетные ограничения в данных до загрузки."""
from datetime import date
from pathlib import Path

import pytest
import yaml

from scenarios.larch_valley.generator import calendar, model

CFG = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())


def test_season_windows():
    assert calendar.season(date(2026, 6, 14), CFG) == "summer"
    assert calendar.season(date(2026, 1, 25), CFG) == "winter"
    assert calendar.season(date(2025, 11, 10), CFG) == "shoulder"
    assert calendar.season_start(date(2026, 1, 25), CFG) == date(2025, 12, 1)
    assert calendar.in_window("01-05", "12-15", "03-15") and not calendar.in_window("06-01", "12-15", "03-15")


@pytest.fixture(scope="module")
def ds():
    return model.build(CFG, CFG["seed"])


def test_same_seed_same_data(ds):
    again = model.build(CFG, CFG["seed"])
    for name in ("fact_sale", "fact_contact", "fact_plan"):
        assert ds.tables[name].equals(again.tables[name]), name


def test_model_checks_pass(ds):
    assert all(r["passed"] for r in model.checks(ds, CFG))


def test_houses_free_on_story_weekend(ds):
    st = CFG["stories"]["houses_free"]
    b = ds.tables["fact_booking"]
    booked = b[(b.d_to > date.fromisoformat(st["from"])) & (b.d_from <= date.fromisoformat(st["to"]))
               & (b.created <= date.fromisoformat(CFG["end"]))]
    assert booked.house_no.nunique() <= st["booked_max"]


def test_no_membership_payment_on_pinned_days(ds):
    pinned = {date.fromisoformat(p["date"]) for p in CFG["stories"]["pinned_days"]}
    assert not set(ds.tables["fact_membership"].paid) & pinned
