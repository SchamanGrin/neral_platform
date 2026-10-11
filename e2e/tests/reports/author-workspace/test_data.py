"""Данные глазами автора: источники и таблицы без DSN, сводки без значений, источники по ключу (A4, A25, A31, A37)."""

import pytest

from aw_kit import Workspace, author_package, pack_files, runs_total
from rs_kit import problem

pytestmark = pytest.mark.local

# Значения текстовых столбцов источника (DATA_SQL набора report-engine) — ни одно не должно уйти автору.
TEXT_VALUES = ("t1", "t2", "a1", "a2", "b1", "b2", "2026-01", "2026-02", "v1")
T2_ONLY = ("9000", "7000", "90", "70")                           # числа чужой области t2


def _walk(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)


def _no_text_values(raw: str, where: str) -> None:
    for v in TEXT_VALUES:
        assert f'"{v}"' not in raw, f"{where}: значение столбца {v!r} в ответе"
    for v in ('"A"', '"B"'):
        assert v not in raw, f"{where}: значение столбца {v} в ответе"


def test_T5_tables_and_new_from_table(asvc, tmp_path):
    """A4 (R3): `sources` и `tables` — без DSN; `new --table` строит dataset.yaml по описанию из сервиса;
    пакет проходит проверку сервиса; строк данных в ответах нет."""
    w = Workspace(asvc, tmp_path)
    w.init()
    src = w.cli("sources", "--json")
    assert src.code == 0, asvc.masked(src.describe())
    assert "postgresql://" not in src.out and asvc.source_pw not in src.out, "DSN источника ушёл автору"
    tables = w.cli("tables", "main", "--json")
    assert tables.code == 0, tables.describe()
    names = {f"{t['schema']}.{t['name']}" for t in (tables.json if isinstance(tables.json, list)
                                                    else tables.json["tables"])}
    assert {"data.sales", "data.meta"} <= names, names
    new = w.cli("new", "x_sales", "--table", "data.sales", "--json")
    assert new.code == 0, new.describe()
    ds = (w.root / "dataset.yaml").read_text()
    for col in ("period", "segment", "amount", "qty"):
        assert col in ds, f"dataset.yaml без столбца {col}"
    for r, where in ((src, "sources"), (tables, "tables"), (new, "new --table")):
        _no_text_values(r.out, where)
    _no_text_values(ds, "dataset.yaml")
    with asvc.author_client() as c:
        raw = c.get("/v1/author/sources/main/tables/data.sales")
        assert raw.status_code == 200, raw.text
        cols = {x["name"]: x for x in raw.json()["columns"]}
        assert {"type", "nullable"} <= set(cols["amount"]), cols["amount"]
        _no_text_values(raw.text, "GET …/tables/data.sales")
    d = w.cli("draft", "--json")
    assert d.code != 2, asvc.masked(d.describe())
    assert not d.json.get("errors") and d.json.get("version"), f"заготовка по таблице не прошла проверку: {d.out}"


def test_T27_profile_summaries_without_values(asvc, tmp_path):
    """A25 (R29): `profile` — число строк, пустые, min/max числовых, различные; значений текстовых столбцов нет;
    сводка — в области ключа (t1: 7 строк, чисел t2 нет)."""
    w = Workspace(asvc, tmp_path)
    w.init()
    r = w.cli("profile", "main", "data.sales", "--json")
    assert r.code == 0, asvc.masked(r.describe())
    _no_text_values(r.out, "profile")
    for v in T2_ONLY:
        assert v not in r.out.replace(".0", ""), f"в сводке число области t2: {v}"
    rows = [v for k, v in _walk(r.json) if "rows" in k.lower() and isinstance(v, int)]
    assert 7 in rows, f"число строк области t1 (7) не найдено: {r.out[:1000]}"
    assert "230" in r.out, "max amount области t1 (230) не найден"
    distinct = [v for k, v in _walk(r.json) if "distinct" in k.lower()]
    assert distinct, "нет числа различных значений"
    col = w.cli("profile", "main", "data.sales", "--column", "segment", "--json")
    assert col.code == 0, col.describe()
    _no_text_values(col.out, "profile --column segment")
    assert 2 in [v for k, v in _walk(col.json) if "distinct" in k.lower()], f"segment: различных ≠ 2: {col.out}"


def test_T33_sources_by_key(author_service, tmp_path):
    """A31 (R35): ключ с `sources: [main]` видит только main; черновик пакета источника other → 403 source_forbidden,
    прогона нет."""
    svc = author_service()
    svc.installation["sources"]["other"] = dict(svc.installation["sources"]["main"], dsn_env="SRC_OTHER_DSN")
    svc.env_extra["SRC_OTHER_DSN"] = svc.source_dsn
    svc.start()
    w = Workspace(svc, tmp_path)
    w.init()
    src = w.cli("sources", "--json")
    assert src.code == 0, src.describe()
    names = [s["name"] for s in (src.json if isinstance(src.json, list) else src.json["sources"])]
    assert names == ["main"], f"ключ видит чужие источники: {names}"
    assert w.cli("tables", "other", "--json").code == 2, "tables чужого источника не отказано"
    assert w.cli("profile", "other", "data.sales", "--json").code == 2, "profile чужого источника не отказано"
    pkg = author_package()
    pkg.files["report.yaml"]["source"]["name"] = "other"
    w.put_package(pkg)
    before = runs_total(svc)
    d = w.cli("draft", "--json")
    assert d.code == 2 and "source_forbidden" in d.out + d.err, svc.masked(d.describe())
    assert runs_total(svc) == before, "прогон черновика чужого источника запущен"
    with svc.author_client() as c:
        r = c.post("/v1/author/drafts", json={"report": "author_sales", "files": pack_files(w.root)})
        problem(r, 403, "source_forbidden")
        v = c.get("/v1/author/reports/author_sales/versions")
        assert v.status_code in (200, 404) and (v.status_code == 404 or v.json() == []), f"версия создана: {v.text}"


def test_T44_profile_small_area_suppressed(author_service, tmp_path):
    """A37 (R29): порог `profile_min_rows` по умолчанию (5): в области 1 и 4 строки min / max, даты и число различных
    скрыты (`too_few_rows`), в области 5 строк — отданы."""
    svc = author_service()
    rows = {"t9": 1, "t4": 4, "t5": 5}
    for tenant, n in rows.items():
        svc.source_db.sql("INSERT INTO data.sales VALUES " + ", ".join(
            f"('2031-0{k + 1}','{tenant}','Z','z{k}',{77701 + k},{k + 1})" for k in range(n)))
        svc.add_author(tenant, scope={"scope_tenant": tenant})
    svc.start()
    for tenant, n in rows.items():
        w = Workspace(svc, tmp_path, key_name=tenant, name=f"ws-{tenant}")
        w.init()
        r = w.cli("profile", "main", "data.sales", "--json")
        assert r.code == 0, svc.masked(r.describe())
        distinct = [v for k, v in _walk(r.json) if "distinct" in k.lower() and isinstance(v, int)]
        if n < 5:
            assert "too_few_rows" in r.out, f"{tenant} ({n} стр.): сводка не скрыта: {r.out[:800]}"
            for leak in ("777", "2031-0"):
                assert leak not in r.out, f"{tenant} ({n} стр.): значение {leak}… отдано"
            assert not distinct, f"{tenant}: число различных отдано"
        else:
            assert "too_few_rows" not in r.out and "777" in r.out, f"{tenant} ({n} стр.): сводка скрыта: {r.out[:800]}"
