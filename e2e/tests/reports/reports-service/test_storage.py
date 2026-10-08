"""М1: документы и слепки, слоты, здоровье и миграции (A9, A10, A12)."""

import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest

from rs_kit import document_id

pytestmark = pytest.mark.local


def test_T19_version_json_and_sheets(svc):
    with svc.client(svc.token()) as c:
        did = document_id(svc.run_ok(c))
        meta = c.get(f"/v1/documents/{did}")
        assert meta.status_code == 200 and len(meta.json()["versions"]) == 1, meta.text
        v = c.get(f"/v1/documents/{did}/versions/1")
        assert v.status_code == 200 and v.json()["status"] == "generated" and v.json()["snapshot_id"], v.text
        h = c.get(f"/v1/documents/{did}/versions/1/html")
    assert h.status_code == 200 and h.headers["content-type"].startswith("text/html"), h.status_code
    assert "nr-doc" in h.text, "HTML версии — не страница листов механизма"


def test_T20_last_version_delete_drops_snapshot(svc):
    with svc.client(svc.token(roles=("viewer", "editor", "debugger"))) as c:
        did = document_id(svc.run_ok(c))
        snap = c.get(f"/v1/documents/{did}/versions/1").json()["snapshot_id"]
        assert c.get(f"/v1/snapshots/{snap}").status_code == 200
        r = c.delete(f"/v1/documents/{did}/versions/1")
        assert r.status_code in (200, 204), r.text
        assert c.get(f"/v1/documents/{did}").status_code == 404
        assert c.get(f"/v1/snapshots/{snap}").status_code == 404, "слепок пережил последнюю версию"


def _slot(c, slot: str, context: dict):
    return c.get("/v1/slots", params={"report": "sales_change", "context": json.dumps(context), "slot": slot})


def test_T21_slot_shows_without_model(svc):
    ctx = {"node": "n:6"}
    a, b = svc.token(sub="alice"), svc.token(sub="bob")
    with svc.client(a) as ca, svc.client(b) as cb:
        assert _slot(ca, "personal", ctx).status_code == 404, "пустой слот не 404"
        da = document_id(svc.run_ok(ca, context=ctx, slot="personal"))
        db_ = document_id(svc.run_ok(cb, context=ctx, slot="personal"))
        ds = document_id(svc.run_ok(ca, context=ctx, slot="shared"))
        calls = len(svc.stub.requests)
        ra, rb = _slot(ca, "personal", ctx), _slot(cb, "personal", ctx)
        sa, sb = _slot(ca, "shared", ctx), _slot(cb, "shared", ctx)
        other = _slot(ca, "personal", {"node": "n:7"})
    assert [r.status_code for r in (ra, rb, sa, sb)] == [200] * 4
    assert ra.json()["document_id"] == da and rb.json()["document_id"] == db_ and da != db_, "personal не разделён по sub"
    assert sa.json()["document_id"] == sb.json()["document_id"] == ds, "shared у разных sub — разные документы"
    assert other.status_code == 404, "другой контекст показал чужой слот"
    assert len(svc.stub.requests) == calls, "показ слота вызвал модель"


def test_T60_metrics_after_run(svc):
    with svc.client(svc.token()) as c:
        svc.run_ok(c)
    r = httpx.get(svc.url + "/metrics")                          # тест ходит изнутри: адрес api — 127.0.0.1
    assert r.status_code == 200, r.status_code
    m = re.search(r'^reports_runs_total\{[^}]*status="succeeded"[^}]*\}\s+([\d.e+]+)', r.text, re.M)
    assert m and float(m.group(1)) >= 1, f"нет счётчика успешных прогонов: {r.text[:500]}"
    for name in ("reports_run_duration_seconds", "reports_queue_depth", "reports_queue_oldest_seconds",
                 "reports_cost_usd_total"):
        assert name in r.text, f"нет метрики {name}"


def test_T22_health_version(svc):
    r = httpx.get(svc.url + "/health")
    assert r.status_code == 200
    body = r.json()
    assert body.get("version") and body.get("db") in ("ok", True, "up"), body


def _migration_files() -> list[Path]:
    repo = Path(os.environ["REPORTS_REPO"])
    return sorted(p for p in (repo / "migrations").glob("[0-9][0-9][0-9][0-9]_*.sql"))


def test_T23_migrations_clean_and_idempotent(service_factory):
    svc = service_factory()
    svc.write_installation()
    svc.migrate()
    files = _migration_files()
    assert files, "в репозитории нет migrations/NNNN_*.sql"
    q = "SELECT count(*) FROM schema_migrations"
    try:
        n1 = int(svc.db.sql(q))
    except RuntimeError:
        n1 = int(svc.db.sql("SELECT count(*) FROM reports.schema_migrations"))
        q = "SELECT count(*) FROM reports.schema_migrations"
    assert n1 == len(files)
    assert svc.db.sql("SELECT to_regclass('reports.run') IS NOT NULL") == "t", "нет таблицы очереди reports.run"
    svc.migrate()
    assert int(svc.db.sql(q)) == n1, "повторный migrate применил миграции ещё раз"
    ref = svc.pg.create_db()                                     # эталон schema.sql — та же структура (R14)
    ref.sql((Path(os.environ["REPORTS_REPO"]) / "migrations" / "schema.sql").read_text(encoding="utf-8"))
    cols = ("SELECT string_agg(table_name || '.' || column_name || ':' || data_type || ':' || is_nullable, ',' "
            "ORDER BY table_name, column_name) FROM information_schema.columns WHERE table_schema = 'reports' "
            "AND table_name <> 'schema_migrations'")
    assert svc.db.sql(cols) == ref.sql(cols), "структура после миграций расходится с эталоном migrations/schema.sql"


def test_T24_db_down_503(svc):
    svc.env_extra["PGPORT"] = "1"
    svc.api_proc.kill()
    svc.api_proc.wait(10)
    svc.api_proc = svc._spawn("api", "api", "--host", "127.0.0.1", "--port", str(svc.port))
    end = time.monotonic() + 30
    r = None
    while time.monotonic() < end:
        try:
            r = httpx.get(svc.url + "/health", timeout=2)
            break
        except httpx.HTTPError:
            time.sleep(0.3)
    assert r is not None and r.status_code == 503, f"/health без базы: {r and r.status_code}"
    with svc.client(svc.token()) as c:
        assert svc.start_run(c).status_code == 503
