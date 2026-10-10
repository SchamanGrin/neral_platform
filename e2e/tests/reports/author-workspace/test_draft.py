"""Черновик: версия и прогон в сервисе, итог агенту, страница черновика по коду, невидимость для хоста, область ключа,
задержка, сбои (A5–A11, A16, A21, A34, A40; раздел 4 спеки)."""

import json
import math
import signal
import subprocess
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

import httpx
import pytest

from aw_kit import (AUTHOR_REPORT, Workspace, author_package, by_area, lint_package, pack_files, runs_total,
                    wait_until)
from lib.chrome import Chrome
from lib.reports_cli import cli_path
from lib.sh import step
from report_engine_pkgs import SCOPE_T1
from rs_kit import INSTALLATION, Gate, document_id, problem, sse_events

pytestmark = pytest.mark.local

PNG = b"\x89PNG\r\n\x1a\n"


def _versions(ws) -> list[dict]:
    r = ws.cli("versions", "--json")
    assert r.code == 0, r.describe()
    return r.json if isinstance(r.json, list) else r.json["versions"]


def _edit_methodology(ws, line: str) -> None:
    p = ws.root / "methodology.md"
    p.write_text(p.read_text() + f"\n{line}\n")


# --- A5–A7 ------------------------------------------------------------------------------------------------------

def test_T6_draft_sample(ws):
    """A5 (R5, R10–R13): `draft` пакета-образца → версия 1, прогон в сервисе, в `.report/drafts/1/` документ, факты,
    трейс, PNG листов; `lint` чист; код 0. Браузер у автора не нужен."""
    r = ws.draft()
    j = r.json
    assert j["status"] == "ready" and j["version"] == 1 and j["run_id"], j
    assert not j.get("errors"), j
    assert j.get("lint") is not None and not (j["lint"].get("issues") if isinstance(j["lint"], dict) else j["lint"]), j
    assert j.get("pages"), "нет ссылок на PNG листов"
    assert j.get("url"), "нет ссылки на страницу черновика"
    d = ws.drafts_dir(1)
    for n in ("result.json", "document.json", "facts.json", "trace.json"):
        assert (d / n).is_file(), f"нет {n} в {d}"
    pngs = sorted((d / "pages").glob("page-*.png"))
    assert pngs and all(p.read_bytes()[:8] == PNG for p in pngs), f"PNG листов: {pngs}"
    assert json.loads((d / "document.json").read_text()).get("blocks"), "document.json без блоков"
    with ws.svc.author_client() as c:
        st = c.get(f"/v1/author/drafts/{j['draft_id']}")
        assert st.status_code == 200 and st.json()["status"] == "ready", st.text
        png = c.get(f"/v1/author/drafts/{j['draft_id']}/pages/1.png")
        assert png.status_code == 200 and png.content[:8] == PNG, png.status_code
        step("артефакты черновика ключом автора (R13): то же, что CLI положил в .report/drafts/1/")
        for name in ("document", "facts", "trace"):
            a = c.get(f"/v1/author/drafts/{j['draft_id']}/artifacts/{name}")
            assert a.status_code == 200 and a.json(), f"артефакт {name}: {a.status_code}"
    step("SSE черновика: поток доходит до done; возобновление по Last-Event-ID не повторяет прочитанное")
    url, auth = f"{ws.svc.url}/v1/author/drafts/{j['draft_id']}/events", {"Authorization": f"Bearer {ws.key}"}
    events = sse_events(url, headers=auth, timeout=60)
    assert events and events[-1]["event"] == "done", f"поток без done: {[e.get('event') for e in events]}"
    first = events[0].get("id")
    assert first, "у событий нет id — возобновление невозможно"
    rest = sse_events(url, headers=auth, last_event_id=first, timeout=60)
    assert first not in [e.get("id") for e in rest] and rest[-1]["event"] == "done", rest
    assert ws.svc.run_of(j["run_id"])["status"] == "succeeded"


def test_T7_same_files_same_version(ws):
    """A6 (R10): повторный `draft` без изменений — та же версия, нового прогона нет; правка methodology.md → версия 2."""
    first = ws.draft().json
    n = runs_total(ws.svc)
    again = ws.draft().json
    assert again["version"] == first["version"], "одинаковые файлы дали новую версию"
    assert runs_total(ws.svc) == n, "повторный draft без изменений запустил прогон"
    _edit_methodology(ws, "Отдельно отметь сегмент с наибольшим вкладом.")
    second = ws.draft().json
    assert second["version"] == first["version"] + 1, second
    assert runs_total(ws.svc) == n + 1


def test_T8_schema_error(ws):
    """A7 (R10, R13): ошибка схемы → `422` с файлом и путём; код CLI 1; версии нет."""
    pkg = author_package()
    del pkg.files["report.yaml"]["title"]
    ws.put_package(pkg)
    r = ws.draft(ok=False)
    assert r.code == 1, ws.svc.masked(r.describe())
    errs = r.json.get("errors") or []
    assert errs and any(e.get("file") == "report.yaml" for e in errs), f"нет ошибки с файлом report.yaml: {r.out}"
    assert all(e.get("path") is not None and e.get("hint") for e in errs if e.get("file") == "report.yaml"), errs
    with ws.svc.author_client() as c:
        raw = c.post("/v1/author/drafts", json={"report": AUTHOR_REPORT, "files": pack_files(ws.root)})
        assert raw.status_code == 422 and raw.json().get("errors"), raw.text
    assert _versions(ws) == [], "версия создана при ошибке схемы"


# --- A8 ---------------------------------------------------------------------------------------------------------

def test_T9_lint_error_blocks_publish(ws):
    """A8 (R12, R17): переполненный KPI → `lint` с id блока и листом; код 1; `publish` → `409 draft_not_ready`,
    боевой версии нет."""
    ws.put_package(lint_package())
    r = ws.draft(ok=False)
    assert r.code == 1, ws.svc.masked(r.describe())
    issues = r.json["lint"]["issues"] if isinstance(r.json["lint"], dict) else r.json["lint"]
    hit = [i for i in issues if i.get("block") == "kpi_total"]
    assert hit and hit[0].get("page") is not None and hit[0].get("rule"), f"lint без kpi_total и листа: {issues}"
    p = ws.cli("publish", "--json")
    assert p.code != 0 and "draft_not_ready" in p.out + p.err, p.describe()
    with ws.svc.author_client() as c:
        problem(c.post(f"/v1/author/reports/{AUTHOR_REPORT}:publish", json={"version": r.json["version"]}),
                409, "draft_not_ready")
    assert not [v for v in _versions(ws) if v["status"] == "published"], "версия с ошибкой lint опубликована"


# --- A9, A10: страница черновика --------------------------------------------------------------------------------

def _open_url(ws, *extra) -> str:
    before = len(ws.opened_urls())
    r = ws.cli("open", *extra)
    assert r.code == 0, ws.svc.masked(r.describe())
    urls = ws.opened_urls()
    assert len(urls) > before, f"`report open` не открыл адрес (BROWSER): {r.describe()}"
    return urls[-1]


def test_T10_draft_page_by_code(ws):
    """A9 (R14, R15): `report open` → страница по одноразовому коду; код убран из адреса; повторный обмен — отказ;
    без сессии — 404; cookie HttpOnly + SameSite=Strict ≤ 8 ч; no-referrer, noindex, frame-ancestors 'none'."""
    ws.draft()
    url = _open_url(ws)
    parts = urlsplit(url)
    assert parts.path == f"/author/{INSTALLATION}/{AUTHOR_REPORT}" and "code=" in parts.query, url
    with Chrome() as ch:
        ch.open(url)
        assert "code=" not in ch.eval("location.href"), "код остался в адресе"
        text = ch.eval("document.body.innerText")
        assert "Черновик" in text and "версия 1" in text, f"шапка черновика: {text[:300]}"
        assert ch.eval("!!document.querySelector('[data-report-ready]')"), "нет признака готовности листов (R14)"
        assert not ch.eval("!!document.querySelector('[contenteditable=\"true\"]')"), "у черновика есть правка"
    step("повторный обмен того же кода и вход без сессии")
    again = httpx.get(url, follow_redirects=True)
    assert again.status_code == 404, f"повторный обмен кода: {again.status_code}"
    assert httpx.get(f"{ws.svc.url}{parts.path}").status_code == 404, "страница без сессии открылась"
    step("заголовки и cookie на свежем коде")
    with httpx.Client(follow_redirects=True) as c:
        r = c.get(_open_url(ws))
        assert r.status_code == 200, r.status_code
        assert r.headers.get("referrer-policy") == "no-referrer", r.headers.get("referrer-policy")
        assert "noindex" in (r.headers.get("x-robots-tag") or ""), r.headers.get("x-robots-tag")
        assert "frame-ancestors 'none'" in (r.headers.get("content-security-policy") or ""), \
            r.headers.get("content-security-policy")
        cookies = [h for resp in [*r.history, r] for h in resp.headers.get_list("set-cookie")]
        assert cookies, "сессия не выдана cookie"
        ck = cookies[0].lower()
        assert "httponly" in ck and "samesite=strict" in ck, cookies[0]
        if "max-age=" in ck:
            assert int(ck.split("max-age=")[1].split(";")[0]) <= 8 * 3600, cookies[0]
        step("чужой отчёт той же сессией — 404")
        assert c.get(f"{ws.svc.url}/author/{INSTALLATION}/sales_change").status_code == 404


def test_T11_stable_and_versioned_links(ws):
    """A10 (R14): после второго черновика стабильная ссылка — версия 2, `/v/1` — версия 1."""
    ws.draft()
    _edit_methodology(ws, "Вторая версия методики.")
    assert ws.draft().json["version"] == 2
    url = _open_url(ws)
    base = f"{ws.svc.url}/author/{INSTALLATION}/{AUTHOR_REPORT}"
    with Chrome() as ch:
        ch.open(url)
        assert "версия 2" in ch.eval("document.body.innerText"), "стабильная ссылка не на последней версии"
        ch.open(base + "/v/1")
        assert "версия 1" in ch.eval("document.body.innerText"), "/v/1 не показывает версию 1"
    v1 = _open_url(ws, "--version", "1")
    assert urlsplit(v1).path == f"/author/{INSTALLATION}/{AUTHOR_REPORT}/v/1", v1


# --- A11, A16 ---------------------------------------------------------------------------------------------------

def test_T12_draft_invisible_to_host(ws):
    """A11 (R11): документ прогона черновика не виден хосту: слотов нет, токен встраивания его не читает."""
    j = ws.draft().json
    did = document_id(ws.svc.run_of(j["run_id"]))
    with ws.svc.client(ws.svc.token(roles=("viewer", "editor", "debugger"))) as c:
        assert c.get(f"/v1/documents/{did}").status_code in (403, 404), "токен встраивания читает документ черновика"
        for slot in ("shared", "personal"):
            r = c.get("/v1/slots", params={"report": AUTHOR_REPORT, "context": "{}", "slot": slot})
            assert r.status_code == 404, f"слот {slot} отдаёт черновик: {r.text[:300]}"
        assert c.get(f"/v1/runs/{j['run_id']}").status_code in (403, 404), "токен встраивания видит прогон черновика"


def test_T17_draft_scope_from_key(author_service, tmp_path):
    """A16 (R9): прогон черновика — в `scope` ключа; область из тела запроса игнорируется."""
    svc = author_service(by_area)
    svc.add_author("t2", scope={"scope_tenant": "t2"})
    svc.start()
    w = Workspace(svc, tmp_path, key_name="t2")
    w.init()
    w.put_package()
    j = w.draft().json
    text = (w.drafts_dir(j["version"]) / "document.json").read_text().replace(" ", "").replace(" ", "")
    assert "7000" in text, "черновик ключа t2 без данных t2"
    _edit_methodology(w, "Версия для проверки области в теле.")
    with svc.author_client("t2") as c:
        r = c.post("/v1/author/drafts", json={"report": AUTHOR_REPORT, "files": pack_files(w.root),
                                              "scope": SCOPE_T1})
        assert r.status_code == 202, r.text
        st = wait_until(lambda: (lambda s: s if s["status"] in ("ready", "failed") else None)(
            c.get(f"/v1/author/drafts/{r.json()['draft_id']}").json()), 180, "итог черновика")
    run = svc.run_of(st["run_id"])
    with svc.client(server_key=True) as c:
        doc = c.get(f"/v1/documents/{document_id(run)}/versions/1").text.replace(" ", "").replace(" ", "")
    assert "7000" in doc, "область из тела запроса применена вместо области ключа"


# --- A21: задержка ----------------------------------------------------------------------------------------------

def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def test_T22_draft_overhead_p95(ws):
    """A21 (R23): 10 черновиков пакета-образца на заглушке: (время draft − время прогона) p95 ≤ 20 с."""
    extra = []
    for i in range(10):
        _edit_methodology(ws, f"Замер {i}.")
        t0 = time.monotonic()
        j = ws.draft().json
        wall = time.monotonic() - t0
        run = ws.svc.run_of(j["run_id"])
        extra.append(wall - (_ts(run["finished_at"]) - _ts(run["started_at"])))
        step("черновик %d: всего %.1f с, сверх прогона %.1f с", i + 1, wall, extra[-1])
    p95 = sorted(extra)[math.ceil(0.95 * len(extra)) - 1]
    assert p95 <= 20, f"p95 добавки к прогону {p95:.1f} с > 20 с: {[round(x, 1) for x in extra]}"


# --- сбои (раздел 4) --------------------------------------------------------------------------------------------

def test_T34_resume_after_cli_drop(author_service, tmp_path):
    """Раздел 4: обрыв CLI во время ожидания → прогон идёт; `report status` дочитывает итог из `.report/`."""
    gate = Gate()
    svc = author_service(gate).start()
    w = Workspace(svc, tmp_path)
    w.init()
    w.put_package()
    p = subprocess.Popen([str(cli_path()), "draft", "--json"], env=w.env(), cwd=w.root, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)
    try:
        assert gate.entered.wait(120), "прогон черновика не дошёл до модели"
    finally:
        p.send_signal(signal.SIGKILL)
        p.wait(10)
    gate.open()
    r = wait_until(lambda: (lambda x: x if x.code == 0 and x.json.get("status") == "ready" else None)(
        w.cli("status", "--json")), 180, "report status → ready", every=2)
    assert (w.drafts_dir(r.json["version"]) / "document.json").is_file(), "status не дочитал файлы итога"


def test_T35_concurrent_identical_drafts(ws):
    """Раздел 4: два одновременных `draft` одних файлов → одна версия."""
    files = pack_files(ws.root)
    out: list[httpx.Response] = []

    def go():
        with ws.svc.author_client() as c:
            out.append(c.post("/v1/author/drafts", json={"report": AUTHOR_REPORT, "files": files}))

    ts = [threading.Thread(target=go) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert all(r.status_code == 202 for r in out), [r.text for r in out]
    assert len({r.json()["version"] for r in out}) == 1, [r.json() for r in out]
    assert len(_versions(ws)) == 1, "одни файлы дали несколько версий"


def test_T37_no_browser_in_worker(author_service, tmp_path):
    """Раздел 4: PNG и lint не построены (браузера в worker нет) → `ready` без `pages`, `lint.error`; publish — 409."""
    svc = author_service()
    svc.env_extra["REPORTS_CHROME"] = str(tmp_path / "no-chrome")
    svc.start()
    w = Workspace(svc, tmp_path)
    w.init()
    w.put_package()
    r = w.draft(ok=False)
    assert r.json["status"] == "ready" and not r.json.get("pages"), r.out
    assert isinstance(r.json.get("lint"), dict) and r.json["lint"].get("error"), r.out
    assert r.code == 1, "черновик без lint — не готов (R13)"
    p = w.cli("publish", "--json")
    assert p.code != 0 and "draft_not_ready" in p.out + p.err, p.describe()


def test_T41_page_session_dies_with_key(author_service, tmp_path):
    """A34 (R15): сессия страницы черновика перепроверяет ключ на каждом запросе — после отзыва ключа `404`.
    `Secure` у cookie на `https` — модульный тест (стенд теста — `http` на loopback)."""
    svc = author_service()
    svc.add_author("temp")
    svc.start()
    w = Workspace(svc, tmp_path, key_name="temp")
    w.init()
    w.put_package()
    w.draft()
    url = _open_url(w)
    path = urlsplit(url).path
    with httpx.Client(follow_redirects=True) as c:
        assert c.get(url).status_code == 200, "страница по коду не открылась"
        assert c.get(f"{svc.url}{path}").status_code == 200, "сессия не действует без кода"
        step("отзыв ключа temp → та же сессия")
        svc.remove_author("temp")
        svc.hup()
        wait_until(lambda: c.get(f"{svc.url}{path}").status_code == 404, 5, "404 сессии после отзыва ключа",
                   every=0.3)


def test_T46_two_drafts_same_version(ws):
    """A40 (R13, R14): два черновика одной версии с разными параметрами — разные `draft_id`; `.report/drafts/<n>/` —
    последний; первый доступен по `draft_id` и странице `/d/{draft_id}`."""
    a = ws.draft("--params", json.dumps({"current": "2026-02", "previous": "2026-01"}), ok=False).json
    b = ws.draft("--params", json.dumps({"current": "2026-01", "previous": "2026-02"}), ok=False).json
    assert a["version"] == b["version"] and a["draft_id"] != b["draft_id"], (a, b)
    res = json.loads((ws.drafts_dir(a["version"]) / "result.json").read_text())
    assert res.get("draft_id") == b["draft_id"], f"локальный каталог версии — не последний черновик: {res}"
    with ws.svc.author_client() as c:
        assert c.get(f"/v1/author/drafts/{a['draft_id']}").status_code == 200, "первый черновик потерян"
    url = _open_url(ws, "--draft", a["draft_id"])
    assert urlsplit(url).path == f"/author/{INSTALLATION}/{AUTHOR_REPORT}/d/{a['draft_id']}", url
