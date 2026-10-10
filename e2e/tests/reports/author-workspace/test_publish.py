"""Публикация, встраивание, откат, один владелец отчёта, версии и аудит (A12, A13, A17, A19, A35; раздел 4)."""

import re
import shutil
import threading

import httpx
import pytest

from aw_kit import (AUTHOR_REPORT, author_package, pack_files, package_hash_of_host_run, runs_total,
                    wait_until)
from lib.sh import step
from rs_kit import problem

pytestmark = pytest.mark.local


def _versions(ws) -> list[dict]:
    r = ws.cli("versions", "--json")
    assert r.code == 0, r.describe()
    return r.json if isinstance(r.json, list) else r.json["versions"]


def _hash_of(ws, n: int) -> str:
    return next(v["hash"] for v in _versions(ws) if v["version"] == n)


def _two_versions(ws) -> None:
    assert ws.draft().json["version"] == 1
    p = ws.root / "methodology.md"
    p.write_text(p.read_text() + "\nВторая версия.\n")
    assert ws.draft().json["version"] == 2


def test_T13_publish_and_embed(ws):
    """A12 (R17, R18): `publish` → хост запускает отчёт на новой версии; фрагменты web component и iframe —
    по `report="<id>"`, без номера версии; CLI кладёт их в `.report/embed.md`."""
    v = ws.draft().json["version"]
    r = ws.cli("publish", "--json")
    assert r.code == 0, ws.svc.masked(r.describe())
    j = r.json
    assert j["version"] == v, j
    wc, iframe = j["embed"]["web_component"], j["embed"]["iframe"]
    assert "<neral-report" in wc and f'report="{AUTHOR_REPORT}"' in wc, wc
    assert re.search(r'mode="(inline|button)', wc) and "installation" in wc, wc
    assert "tokenProvider" in wc or "tokenProvider" in str(j["embed"]), "нет tokenProvider для signed (R18)"
    assert f"/embed/{AUTHOR_REPORT}" in iframe and "<iframe" in iframe, iframe
    for frag in (wc, iframe):
        assert not re.search(r"version[=:\"/]\s*\"?\d|/v/\d", frag), f"фрагмент привязан к версии: {frag}"
    embed_md = ws.root / ".report" / "embed.md"
    assert embed_md.is_file() and "<neral-report" in embed_md.read_text(), "нет .report/embed.md"
    step("хост запускает опубликованный отчёт токеном встраивания")
    assert package_hash_of_host_run(ws.svc) == _hash_of(ws, v), "хост запускает не опубликованную версию"
    page = httpx.get(f"{ws.svc.url}/embed/{AUTHOR_REPORT}", params={"mode": "inline"})
    assert page.status_code == 200, f"iframe опубликованного отчёта: {page.status_code}"


def test_T14_rollback_without_rerun(ws):
    """A13 (R17): `publish --version 1` после версии 2 → прогоны хоста на версии 1; publish не проверяет и не гоняет
    заново."""
    _two_versions(ws)
    assert ws.cli("publish", "--json").json["version"] == 2
    assert package_hash_of_host_run(ws.svc) == _hash_of(ws, 2)
    runs, calls = runs_total(ws.svc), len(ws.svc.stub.requests)
    r = ws.cli("publish", "--version", "1", "--json")
    assert r.code == 0 and r.json["version"] == 1, ws.svc.masked(r.describe())
    assert runs_total(ws.svc) == runs and len(ws.svc.stub.requests) == calls, "publish запустил прогон"
    assert package_hash_of_host_run(ws.svc) == _hash_of(ws, 1), "откат не переключил прогоны хоста"


def test_T18_single_owner(ws):
    """A17 (R19): отчёт автора + пакет с тем же id в каталоге → `sync`: `report_owned_by_author` для него, прочие
    опубликованы; черновик отчёта каталога — `409 report_owned_by_directory`."""
    ws.draft()
    assert ws.cli("publish", "--json").code == 0
    h = _hash_of(ws, 1)
    dup = author_package()
    dup.files["methodology.md"] += "\nКопия в каталоге.\n"
    ws.svc.add_package(dup, AUTHOR_REPORT)
    extra = author_package("other_dir")
    ws.svc.add_package(extra, "other_dir")
    r = ws.svc.sync()
    assert r.status_code == 200, r.text
    assert "report_owned_by_author" in r.text and AUTHOR_REPORT in r.text, f"sync без ошибки владельца: {r.text}"
    assert package_hash_of_host_run(ws.svc) == h, "sync подменил отчёт автора"
    with ws.svc.client(ws.svc.token()) as c:
        assert ws.svc.start_run(c, report="other_dir").status_code == 202, "прочие пакеты не опубликованы"
    pkg = author_package("sales_change")
    ws.put_package(pkg)
    d = ws.draft(ok=False)
    assert d.code == 2 and "report_owned_by_directory" in d.out + d.err, d.describe()


def test_T20_versions_and_audit(author_service, tmp_path):
    """A19 (R20, R21): `versions` — статусы и имя ключа; `draft` и `publish` оставляют записи аудита."""
    from aw_kit import Workspace
    svc = author_service()
    svc.add_author("second")
    svc.start()
    ws = Workspace(svc, tmp_path)
    ws.init()
    ws.put_package()
    _two_versions(ws)
    assert ws.cli("publish", "--version", "1", "--json").code == 0
    other = Workspace(svc, tmp_path, key_name="second", name="ws2")
    other.root = ws.root                                         # тот же каталог, другой ключ
    assert other.cli("publish", "--version", "2", "--json").code == 0
    rows = {v["version"]: v for v in _versions(ws)}
    assert rows[2]["status"] == "published" and rows[1]["status"] == "previous", rows
    assert rows[1]["author"] == "owner" and rows[1]["key_id"] == "k1" and rows[1]["source"] == "main", rows[1]
    assert rows[1]["hash"] and rows[1].get("created_at"), rows[1]
    assert rows[1].get("checks") is not None, "в списке версий нет итога проверок"
    audit = svc.db.sql("SELECT author || ':' || action || ':' || version FROM reports.author_event "
                       "WHERE report = 'author_sales' ORDER BY at").split()
    for need in ("owner:draft:1", "owner:draft:2", "owner:publish:1", "second:publish:2"):
        assert need in audit, f"нет записи аудита {need}: {audit}"


def test_T36_concurrent_publish(ws):
    """Раздел 4, A35 (R19a): два `publish` одновременно выполняются по очереди: каждый отвечает своей версией, боевая —
    версия последнего события аудита; два события."""
    _two_versions(ws)
    out: list[httpx.Response] = []

    def go(n):
        with ws.svc.author_client() as c:
            out.append(c.post(f"/v1/author/reports/{AUTHOR_REPORT}:publish", json={"version": n}))

    ts = [threading.Thread(target=go, args=(n,)) for n in (1, 2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert all(r.status_code == 200 for r in out), [r.text for r in out]
    assert sorted(r.json()["version"] for r in out) == [1, 2], [r.text for r in out]
    published = [v["version"] for v in _versions(ws) if v["status"] == "published"]
    assert len(published) == 1, f"боевых версий: {published}"
    last = ws.svc.db.sql("SELECT version FROM reports.author_event WHERE action = 'publish' "
                         "ORDER BY id DESC LIMIT 1")
    assert int(last) == published[0], f"боевая {published[0]}, последнее событие publish — {last}"
    assert package_hash_of_host_run(ws.svc) == _hash_of(ws, published[0])
    n = int(ws.svc.db.sql("SELECT count(*) FROM reports.author_event WHERE action = 'publish'"))
    assert n == 2, f"событий publish: {n}"


def test_T38_author_routes_reject_other_credentials(ws):
    """Раздел 3: `/v1/author/*` — только ключ автора; токен встраивания и ключ CI — 403; без ключа и чужой — 401."""
    paths = ("/v1/author/whoami", "/v1/author/sources", f"/v1/author/reports/{AUTHOR_REPORT}/versions")
    with ws.svc.client(ws.svc.token(roles=("viewer", "editor", "debugger"))) as emb, \
            ws.svc.client(server_key=True) as ci:
        for p in paths:
            problem(emb.get(p), 403, "forbidden")
            problem(ci.get(p), 403, "forbidden")
    for p in paths:
        problem(httpx.get(ws.svc.url + p), 401, "unauthenticated")
        problem(httpx.get(ws.svc.url + p, headers={"Authorization": "Bearer ak-e2e-" + "0" * 64}), 401,
                "unauthenticated")
    with ws.svc.author_client() as c:
        who = c.get("/v1/author/whoami")
        assert who.status_code == 200, who.text
        assert {"installation", "author", "key_id", "rights", "reports", "sources", "expires"} <= set(who.json()), \
            who.json()
        problem(c.post("/v1/admin/packages:sync"), 403, "forbidden")


def _sync_result(svc) -> str:
    """`sync` — синхронно (200) или задачей (202 → опрос `/v1/admin/syncs/{id}`, R5 `reports-service`)."""
    with svc.client(server_key=True) as admin:
        admin.timeout = httpx.Timeout(180)                       # сервис вправе ждать sync до 120 с (R5)
        r = admin.post("/v1/admin/packages:sync")
    if r.status_code == 200:
        return r.text
    assert r.status_code == 202 and r.json().get("sync_id"), r.text
    with svc.client(server_key=True) as admin:
        st = wait_until(lambda: (lambda x: x if x.status_code == 200 and x.json().get("status") in
                                 ("succeeded", "failed") else None)(admin.get(f"/v1/admin/syncs/{r.json()['sync_id']}")),
                        120, "итог sync", every=0.5)
    return st.text


def test_T42_first_draft_vs_sync_single_owner(ws):
    """A35 (R19a): первый `draft` нового отчёта и `sync` каталога с тем же `id` одновременно → ровно один владелец:
    либо черновик принят и `sync` даёт `report_owned_by_author`, либо `sync` опубликовал и черновик — 409. Пересечение
    чёрным ящиком не гарантировать — пять раундов на разных `id` и сверка владельца в базе; блокировку строки
    проверяет модульный тест."""
    for i in range(5):
        rid = f"race_sales_{i}"
        for old in ws.svc.packages_dir.glob("race_sales_*"):     # итог sync — только про отчёт этого раунда
            shutil.rmtree(old)
        ws.svc.add_package(author_package(rid), rid)
        ws.put_package(author_package(rid))
        files = pack_files(ws.root)
        out: dict = {}
        go = threading.Barrier(2)

        def do_sync():
            go.wait()
            out["sync"] = _sync_result(ws.svc)

        def do_draft():
            with httpx.Client(base_url=ws.svc.url, headers={"Authorization": f"Bearer {ws.key}"}, timeout=180) as c:
                go.wait()
                out["draft"] = c.post("/v1/author/drafts", json={"report": rid, "files": files})

        ts = [threading.Thread(target=do_sync), threading.Thread(target=do_draft)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(240)
        d, sync_text = out["draft"], out["sync"]
        author_won = d.status_code == 202
        directory_won = d.status_code == 409 and d.json().get("code") == "report_owned_by_directory"
        assert author_won or directory_won, f"{rid}: черновик {d.status_code} {d.text[:300]}"
        owned = "report_owned_by_author" in sync_text and rid in sync_text
        assert owned == author_won, f"{rid}: два владельца или ни одного: draft {d.status_code}, sync {sync_text[:500]}"
        owner = ws.svc.db.sql(f"SELECT owner FROM reports.package WHERE report_id = '{rid}'").strip()
        assert owner == ("author" if author_won else "directory"), f"{rid}: владелец в базе {owner!r}"
