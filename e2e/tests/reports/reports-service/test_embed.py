"""М2: встраивание в браузере — web component, iframe и postMessage, ссылка, код вне адреса (A17–A20).

Хост — голая HTML-страница на своём origin (`HostServer`); чужой origin — тот же сервер под именем `localhost`.
Браузер — `chrome-headless-shell` (`lib/chrome.py`).
"""

import json
import re
import time

import httpx
import pytest

from lib.chrome import Chrome
from rs_kit import (INSTALLATION, REPORT, Gate, HostServer, attach_page, document_id, page_target, page_targets,
                    public_package, runs_count, wait_js)

pytestmark = pytest.mark.local

READY = "document.documentElement.dataset.reportReady = '1';"


@pytest.fixture
def host():
    h = HostServer("127.0.0.1")
    yield h
    h.stop()


@pytest.fixture
def foreign():
    h = HostServer("localhost")
    yield h
    h.stop()


def widget_page(svc, token: str, mode: str, context: dict, slot: str = "personal") -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
<neral-report id="w" report="{REPORT}" mode="{mode}" api="{svc.url}" installation="{INSTALLATION}" slot="{slot}">
</neral-report>
<script type="module">
window.__events = [];
const w = document.getElementById("w");
for (const t of ["started", "ready", "error", "refreshed"])
  w.addEventListener("neral-report:" + t, (e) => window.__events.push({{type: t, detail: e.detail ?? null}}));
await import("{svc.url}/widget/neral-report.js");
await customElements.whenDefined("neral-report");
w.tokenProvider = async () => {json.dumps(token)};
w.context = {json.dumps(context)};
{READY}
</script></body></html>"""


def part(name: str) -> str:
    return f"document.getElementById('w').shadowRoot?.querySelector('[part~=\"{name}\"]')"


def has(name: str) -> str:
    """Есть ли часть виджета: true / false (найденный элемент CDP отдаёт пустым объектом `{}`)."""
    return f"!!{part(name)}"


def events(ch) -> list[str]:
    return [e["type"] for e in ch.eval("window.__events")]


def test_T35_widget_module_once(service_factory):
    svc = service_factory().start()
    r = httpx.get(svc.url + "/widget/neral-report.js")
    assert r.status_code == 200 and "javascript" in r.headers.get("content-type", ""), r.headers
    assert "customElements.get" in r.text, "повторная регистрация имени не проверяется"


def test_T36_button_runs_and_opens_report(service_factory, host):
    gate = Gate()
    svc = service_factory(gate, origins=(host.origin,)).start()
    url = host.page("/button.html", widget_page(svc, svc.token(), "button", {"node": "n:6"}))
    with Chrome() as ch:
        ch.call("Target.setDiscoverTargets", {"discover": True}, session=False)
        ch.open(url)
        wait_js(ch, has("run"), what="кнопка [part=run]")
        ch.eval(part("run") + ".click()")
        assert gate.entered.wait(60), "кнопка не запустила прогон"
        wait_js(ch, part("status") + "?.textContent.trim()", what="прогресс в кнопке")
        gate.open()
        wait_js(ch, "window.__events.some(e => e.type === 'ready')", timeout=120, what="событие ready")
        assert "started" in events(ch) and "error" not in events(ch), ch.eval("window.__events")
        tab = page_target(ch, f"{svc.url}/documents/")           # вкладка, открытая кнопкой, в том же браузере
        assert tab, f"страница отчёта не открылась в новой вкладке: {page_targets(ch)}"
        attach_page(ch, tab)
        assert ch.ready_state == "1"
        assert ch.eval("document.querySelectorAll('.nr-sheet').length") >= 1
        assert "code=" not in ch.eval("location.href"), "одноразовый код остался в адресе страницы отчёта"


def test_T37_inline_slot_refresh_context(service_factory, host):
    svc = service_factory(origins=(host.origin,)).start()
    tok = svc.token(sub="alice")
    with svc.client(tok) as c:
        svc.run_ok(c, context={"node": "n:6"}, slot="personal")
    calls, runs = len(svc.stub.requests), runs_count(svc)
    url = host.page("/inline.html", widget_page(svc, tok, "inline", {"node": "n:6"}))
    with Chrome() as ch:
        ch.open(url)
        wait_js(ch, has("document"), what="документ слота")
        label = wait_js(ch, part("data-label") + "?.textContent", what="метка данных")
        assert "Данные" in label, label
        assert ch.eval(has("history")), "нет ссылки на прежние документы слота"
        assert len(svc.stub.requests) == calls and runs_count(svc) == runs, "показ слота вызвал модель"
        ch.eval(f"document.getElementById('w').context = {json.dumps({'node': 'n:7'})}")
        wait_js(ch, has("generate"), what="«Сформировать» для нового контекста")
        time.sleep(2)
        assert len(svc.stub.requests) == calls and runs_count(svc) == runs, "смена контекста вызвала модель"
        ch.eval(f"document.getElementById('w').context = {json.dumps({'node': 'n:6'})}")
        wait_js(ch, has("refresh"), what="кнопка «Обновить»")
        ch.eval(part("refresh") + ".click()")
        wait_js(ch, "window.__events.some(e => e.type === 'refreshed')", timeout=120, what="событие refreshed")
        assert runs_count(svc) == runs + 1, "«Обновить» не запустило новый прогон"


def public_widget_page(svc, context: dict) -> str:
    """Виджет инсталляции `public` без `tokenProvider`: токен и метку `sub` виджет берёт сам (R16, R20)."""
    return f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
<neral-report id="w" report="sales_public" mode="inline" api="{svc.url}" installation="{INSTALLATION}" slot="personal">
</neral-report>
<script type="module">
window.__events = [];
const w = document.getElementById("w");
for (const t of ["started", "ready", "error", "refreshed"])
  w.addEventListener("neral-report:" + t, (e) => window.__events.push({{type: t, detail: e.detail ?? null}}));
await import("{svc.url}/widget/neral-report.js");
await customElements.whenDefined("neral-report");
w.context = {json.dumps(context)};
{READY}
</script></body></html>"""


def test_T62_public_widget_keeps_personal_slot(service_factory, host):
    """R16, R20: аноним сформировал отчёт в личном слоте; после перезагрузки страницы виджет показывает его без модели."""
    svc = service_factory(origins=(host.origin,))
    svc.add_package()
    pub = public_package()
    pub.files["report.yaml"]["id"] = "sales_public"
    svc.add_package(pub, "sales_public")
    svc.write_installation(mode="public", keys={}, public_scope={"scope_tenant": "t1"})
    svc.start()
    url = host.page("/public.html", public_widget_page(svc, {"node": "n:6"}))
    with Chrome() as ch:
        ch.open(url)
        wait_js(ch, has("generate"), what="«Сформировать» в пустом слоте")
        ch.eval(part("generate") + ".click()")
        wait_js(ch, has("document"), timeout=120, what="документ после формирования")
        calls, runs = len(svc.stub.requests), runs_count(svc)
        ch.eval("location.reload()")
        time.sleep(1)
        wait_js(ch, "document.documentElement.dataset.reportReady === '1'", what="готовность после перезагрузки")
        wait_js(ch, has("document"), what="документ личного слота после перезагрузки")
        assert len(svc.stub.requests) == calls and runs_count(svc) == runs, "показ слота после перезагрузки вызвал модель"


def embed_page(svc, code: str, foreign_frame: str | None = None) -> str:
    evil = f'<iframe id="evil" src="{foreign_frame}"></iframe>' if foreign_frame else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
<iframe id="rep" src="{svc.url}/embed/{REPORT}?mode=inline&code={code}" width="900" height="700"></iframe>
{evil}
<script>
window.__msgs = [];
window.addEventListener("message", (e) => {{ if (e.origin === {json.dumps(svc.url)}) window.__msgs.push(e.data); }});
window.send = (msg) => document.getElementById("rep").contentWindow.postMessage(msg, {json.dumps(svc.url)});
{READY}
</script></body></html>"""


EVIL = """<!doctype html><script>
setTimeout(() => { for (const t of ["refresh", "context"])
  parent.frames[0].postMessage({type: t, payload: {node: "n:6"}}, "*"); }, 500);
</script>"""


def _session_code(svc, tok: str) -> str:
    with svc.client(tok) as c:
        r = c.post("/v1/codes", json={"kind": "session"})
        assert r.status_code in (200, 201), r.text
        return r.json()["code"]


def _types(ch) -> list[str]:
    return [m.get("type") for m in ch.eval("window.__msgs") or []]


def test_T38_iframe_protocol_and_foreign_messages(service_factory, host, foreign):
    svc = service_factory(origins=(host.origin,)).start()
    tok = svc.token()
    with svc.client(tok) as c:
        svc.run_ok(c)
    evil = foreign.page("/evil.html", EVIL)
    url = host.page("/embed.html", embed_page(svc, _session_code(svc, tok), evil))
    with Chrome() as ch:
        ch.open(url)
        wait_js(ch, "window.__msgs.some(m => m.type === 'ready')", what="сообщение ready из iframe")
        runs = runs_count(svc)
        time.sleep(4)                                            # чужой фрейм шлёт refresh и context
        assert runs_count(svc) == runs, "сообщение с чужого origin запустило прогон"
        ch.eval("send({type: 'refresh', payload: {}})")
        end = time.monotonic() + 30
        while runs_count(svc) == runs and time.monotonic() < end:
            time.sleep(0.3)
        assert runs_count(svc) == runs + 1, "refresh от хоста не запустил прогон"


def test_T39_iframe_foreign_ancestor_blocked(service_factory, host, foreign):
    svc = service_factory(origins=(host.origin,)).start()
    url = foreign.page("/embed.html", embed_page(svc, _session_code(svc, svc.token())))
    with Chrome() as ch:
        ch.open(url)
        # Блокировка — по состоянию фрейма: заблокированный iframe браузер переводит на страницу ошибки. Событие CSP
        # в консоли Chrome доставляет в сеанс CDP не всегда (~30 % запусков, прогон 1) — оно не обязательно.
        end, url_rep = time.monotonic() + 15, ""
        while time.monotonic() < end:
            kids = ch.call("Page.getFrameTree")["frameTree"].get("childFrames", [])
            url_rep = next((k["frame"]["url"] for k in kids if k["frame"].get("name") == "rep"), "")
            if url_rep.startswith("chrome-error://"):
                break
            time.sleep(0.2)
        errs = " ".join(ch.console_errors())
        assert url_rep.startswith("chrome-error://"), f"iframe на чужом origin не заблокирован: {url_rep} {errs[:300]}"
        time.sleep(3)
        assert not ch.eval("window.__msgs.length"), "iframe на чужом origin прислал сообщения"


def test_T40_token_message_extends_session(service_factory, host):
    svc = service_factory(origins=(host.origin,)).start()
    short = svc.token(ttl=20)
    with svc.client(short) as c:
        svc.run_ok(c)
    pages = {
        "stale": host.page("/stale.html", embed_page(svc, _session_code(svc, short))),
        "renewed": host.page("/renewed.html", embed_page(svc, _session_code(svc, short))),
    }
    with Chrome() as a, Chrome() as b:
        a.open(pages["stale"])
        b.open(pages["renewed"])
        for ch in (a, b):
            wait_js(ch, "window.__msgs.some(m => m.type === 'ready')", what="ready")
        b.eval(f"send({{type: 'token', payload: {{token: {json.dumps(svc.token(ttl=600))}}}}})")
        time.sleep(85)                                           # короткий токен истёк с учётом допуска часов 60 с (R15)
        runs = runs_count(svc)
        b.eval("send({type: 'refresh', payload: {}})")
        end = time.monotonic() + 30
        while runs_count(svc) == runs and time.monotonic() < end:
            time.sleep(0.3)
        assert runs_count(svc) == runs + 1, "после сообщения token сеанс не продлён"
        a.eval("send({type: 'refresh', payload: {}})")
        err = wait_js(a, "window.__msgs.find(m => m.type === 'error')", what="error после истечения токена")
        assert "unauthenticated" in json.dumps(err), err


def test_T41_link_read_only_and_code_removed(service_factory):
    svc = service_factory().start()
    with svc.client(svc.token(roles=("viewer", "editor"))) as c:
        did = document_id(svc.run_ok(c))
        code = c.post("/v1/codes", json={"kind": "link", "document_id": did}).json()["code"]
    with Chrome() as ch:
        ch.open(f"{svc.url}/r/{did}?code={code}")
        assert ch.ready_state == "1"
        assert ch.eval("document.querySelectorAll('.nr-sheet').length") >= 1
        assert "code=" not in ch.eval("location.href"), "код остался в адресе"
        assert not ch.eval("document.querySelector('[contenteditable=\"true\"], input, textarea')"), \
            "страница по ссылке позволяет править"
    with Chrome() as ch:                                         # ссылка живёт, пока жив документ (О3)
        ch.open(f"{svc.url}/r/{did}?code={code}")
        assert ch.ready_state == "1" and ch.eval("document.querySelectorAll('.nr-sheet').length") >= 1, \
            "ссылка на документ не открылась повторно"
