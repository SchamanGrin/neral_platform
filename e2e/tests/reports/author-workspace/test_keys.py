"""Ключ автора: права, отчёты по префиксу, срок, отзыв без рестарта (A14, A15, A33, A36, A39)."""

import json
import time
from datetime import date, timedelta

import httpx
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
    """A15, A36 (R6, R7): истёкший ключ → 401; удалённый из конфига → 401 не позже 60 с без рестарта; SIGHUP — сразу;
    CLI говорит «ключ недействителен»."""
    svc = author_service()
    svc.add_author("old", expires=(date.today() - timedelta(days=1)).isoformat())
    svc.add_author("gone")
    svc.add_author("hup")
    svc.add_author("rot")
    svc.add_key("rot", "k2")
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
        step("ротация (A36): у автора rot ключи k1, k2; отзыв k1 — k2 работает, whoami называет key_id")
        with svc.author_client("rot/k1") as k1, svc.author_client("rot/k2") as k2:
            assert k1.get("/v1/author/whoami").status_code == 200
            svc.remove_key("rot", "k1")
            svc.hup()
            wait_until(lambda: k1.get("/v1/author/whoami").status_code == 401, 5, "401 старого ключа", every=0.3)
            who = k2.get("/v1/author/whoami")
            assert who.status_code == 200 and who.json().get("key_id") == "k2", who.text
        step("отзыв без сигнала — не позже 60 с")
        svc.remove_author("gone")
        t0 = time.monotonic()
        wait_until(lambda: c.get("/v1/author/whoami").status_code == 401, 65, "401 после удаления ключа", every=1)
        step("ключ отозван за %.0f с", time.monotonic() - t0)
        assert (svc.api_proc.pid, [p.pid for p in svc.workers]) == pids, "сервис перезапускался"
        assert svc.api_proc.poll() is None, "api завершился от SIGHUP"


def test_T40_foreign_drafts_and_versions(author_service, tmp_path):
    """A33 (R9a): итог, события, PNG, артефакты и страница черновика — только его автору и при текущих правах (другому
    и после сужения `sources` — 404); версии фильтруются по источнику, файлы версии и `publish` — 403."""
    svc = author_service()
    svc.installation["sources"]["other"] = dict(svc.installation["sources"]["main"], dsn_env="SRC_OTHER_DSN")
    svc.env_extra["SRC_OTHER_DSN"] = svc.source_dsn
    svc.add_author("peer")
    svc.add_author("elsewhere", sources=("other",))
    svc.add_author("shrink")
    svc.start()
    w = Workspace(svc, tmp_path)
    w.init()
    w.put_package()
    j = w.draft().json
    d = j["draft_id"]
    step("другой автор с тем же источником: черновик owner не виден, версии (без данных) — видны")
    with svc.author_client("peer") as c:
        for path in (f"/v1/author/drafts/{d}", f"/v1/author/drafts/{d}/pages/1.png",
                     f"/v1/author/drafts/{d}/artifacts/facts", f"/v1/author/drafts/{d}/artifacts/document",
                     f"/v1/author/drafts/{d}/events"):
            assert c.get(path).status_code == 404, f"чужой черновик открыт: {path}"
        assert c.get(f"/v1/author/reports/{AUTHOR_REPORT}/versions").status_code == 200
    p = Workspace(svc, tmp_path, key_name="peer", name="wsp")
    p.init()
    p.put_package()
    o = p.cli("open", "--version", str(j["version"]))
    if o.code == 0 and p.opened_urls():
        assert httpx.get(p.opened_urls()[-1], follow_redirects=True).status_code == 404, "чужая страница черновика"
    step("автор без источника версии: в versions её нет; файлы версии, publish — 403")
    with svc.author_client("elsewhere") as c:
        vs = c.get(f"/v1/author/reports/{AUTHOR_REPORT}/versions")
        assert vs.status_code in (200, 403), vs.text
        if vs.status_code == 200:
            assert j["version"] not in [v["version"] for v in vs.json()], f"версия чужого источника в списке: {vs.text}"
        assert c.get(f"/v1/author/reports/{AUTHOR_REPORT}/versions/{j['version']}/files").status_code == 403
        r = c.post(f"/v1/author/reports/{AUTHOR_REPORT}:publish", json={"version": j["version"]})
        assert r.status_code == 403, r.text

    step("сужение sources автора shrink после черновика → его черновик 404")
    sh = Workspace(svc, tmp_path, key_name="shrink", name="wss")
    sh.init()
    sh.put_package()
    sd = sh.draft().json["draft_id"]
    with svc.author_client("shrink") as c:
        assert c.get(f"/v1/author/drafts/{sd}").status_code == 200
        authors = json.loads(json.dumps(svc.installation["authors"]))
        authors["shrink"]["sources"] = ["other"]
        svc.write_installation(authors=authors)
        svc.hup()
        wait_until(lambda: c.get(f"/v1/author/drafts/{sd}/artifacts/facts").status_code == 404, 5,
                   "404 на свой черновик после сужения sources", every=0.3)
        assert c.get(f"/v1/author/drafts/{sd}").status_code == 404


def test_T45_same_files_other_author(author_service, tmp_path):
    """A39 (R10): второй автор с теми же файлами — та же версия, но свой `draft_id` и свой прогон; итог читается."""
    svc = author_service()
    svc.add_author("peer")
    svc.start()
    a = Workspace(svc, tmp_path)
    a.init()
    a.put_package()
    ja = a.draft().json
    b = Workspace(svc, tmp_path, key_name="peer", name="wsb")
    b.init()
    b.put_package()
    jb = b.draft().json
    assert jb["version"] == ja["version"], "те же файлы — другая версия"
    assert jb["draft_id"] != ja["draft_id"] and jb["run_id"] != ja["run_id"], "второй автор получил чужой черновик"
    with svc.author_client("peer") as c:
        st = c.get(f"/v1/author/drafts/{jb['draft_id']}")
        assert st.status_code == 200 and st.json()["status"] == "ready", st.text
