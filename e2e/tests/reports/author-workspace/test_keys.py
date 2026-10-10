"""Ключ автора: права, отчёты по префиксу, срок, отзыв без рестарта (A14, A15)."""

import time
from datetime import date, timedelta

import pytest

from aw_kit import AUTHOR_REPORT, Workspace, author_package, pack_files, wait_until
from lib.sh import step
from rs_kit import problem

pytestmark = pytest.mark.local


def test_T15_rights_and_report_prefix(author_service, tmp_path):
    """A14 (R9): ключ `rights: [draft]` → publish 403; ключ `reports: ["a*"]` → черновик отчёта `b…` 403."""
    svc = author_service()
    svc.add_author("drafter", rights=("draft",))
    svc.add_author("aonly", reports=("a*",))
    svc.start()
    w = Workspace(svc, tmp_path, key_name="drafter")
    w.init()
    w.put_package()
    v = w.draft().json["version"]
    p = w.cli("publish", "--json")
    assert p.code == 2, p.describe()
    with svc.author_client("drafter") as c:
        problem(c.post(f"/v1/author/reports/{AUTHOR_REPORT}:publish", json={"version": v}), 403, "forbidden")
    a = Workspace(svc, tmp_path, key_name="aonly", name="wsa")
    a.init()
    a.put_package(author_package("b_sales"))
    d = a.cli("draft", "--json")
    assert d.code == 2, d.describe()
    with svc.author_client("aonly") as c:
        problem(c.post("/v1/author/drafts", json={"report": "b_sales", "files": pack_files(a.root)}), 403, "forbidden")
        assert c.get(f"/v1/author/reports/b_sales/versions").status_code in (403, 404)
    a.put_package(author_package("a_sales"))
    assert a.draft().json["version"] == 1, "ключ a* не создал черновик отчёта a_sales"


def test_T16_expired_and_revoked_key(author_service, tmp_path):
    """A15 (R6, R7): истёкший ключ → 401; удалённый из конфига → 401 не позже 60 с без рестарта; SIGHUP — сразу;
    CLI говорит «ключ недействителен»."""
    svc = author_service()
    svc.add_author("old", expires=(date.today() - timedelta(days=1)).isoformat())
    svc.add_author("gone")
    svc.add_author("hup")
    svc.start()
    with svc.author_client("old") as c:
        problem(c.get("/v1/author/whoami"), 401, "unauthenticated")
    w = Workspace(svc, tmp_path, key_name="old")
    w.init()
    r = w.cli("sources", "--json")
    assert r.code == 2 and "report login" in r.out + r.err, r.describe()

    with svc.author_client("gone") as c, svc.author_client("hup") as h:
        assert c.get("/v1/author/whoami").status_code == 200
        assert h.get("/v1/author/whoami").status_code == 200
        pids = (svc.api_proc.pid, [p.pid for p in svc.workers])
        step("отзыв по SIGHUP")
        svc.remove_author("hup")
        svc.hup()
        wait_until(lambda: h.get("/v1/author/whoami").status_code == 401, 5, "401 после SIGHUP", every=0.3)
        step("отзыв без сигнала — не позже 60 с")
        svc.remove_author("gone")
        t0 = time.monotonic()
        wait_until(lambda: c.get("/v1/author/whoami").status_code == 401, 65, "401 после удаления ключа", every=1)
        step("ключ отозван за %.0f с", time.monotonic() - t0)
        assert (svc.api_proc.pid, [p.pid for p in svc.workers]) == pids, "сервис перезапускался"
        assert svc.api_proc.poll() is None, "api завершился от SIGHUP"
