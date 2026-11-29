"""М3: страница отчёта — листы, правка, конфликт, обрезание, журнал правок, показ правок, печать (A21–A25)."""

import copy
import re
import threading

import pytest

from lib.chrome import Chrome, pdf_page_count
from report_engine_pkgs import sales_package
from rs_kit import document_id, problem, wait_js

pytestmark = pytest.mark.local

FIREFOX_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"


def _editor(svc):
    return svc.client(svc.token(roles=("viewer", "editor")))


def _doc(c, did, n=1) -> dict:
    r = c.get(f"/v1/documents/{did}/versions/{n}")
    assert r.status_code == 200, r.text
    return r.json()


def _blocks(doc: dict, type_: str) -> list[dict]:
    return [b for b in doc["blocks"] if b.get("type") == type_]


def _edited(doc: dict) -> tuple[dict, dict, dict]:
    """Копия документа: первый абзац текста переписан, первое KPI — новое число. Возвращает (документ, текст, KPI)."""
    d = copy.deepcopy(doc)
    text = _blocks(d, "text")[0]
    text["paragraphs"][0]["runs"] = [{"text": "Текст поправлен человеком."}]
    kpi = _blocks(d, "kpi")[0]
    kpi["value"] = 12345
    kpi["text"] = "12 345"
    return d, text, kpi


def _put(c, did, base: int, doc: dict):
    return c.put(f"/v1/documents/{did}/versions", json={"base_version": base, "document": doc})


def _open_page(svc, c, did) -> str:
    code = c.post("/v1/codes", json={"kind": "session"}).json()["code"]
    return f"{svc.url}/documents/{did}?code={code}"


def test_T42_page_sheets_and_controls(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        url = _open_page(svc, c, did)
    with Chrome() as ch:
        ch.open(url)
        assert ch.ready_state == "1"
        assert ch.eval("document.querySelectorAll('.nr-sheet').length") >= 1
        assert "Данные" in ch.eval("document.body.innerText"), "нет метки данных (F13)"
        for p in ("versions", "edits", "print"):
            assert ch.eval(f"!!document.querySelector('[data-part=\"{p}\"]')"), f"нет элемента {p}"
        assert ch.eval("!!document.querySelector('[contenteditable=\"true\"]')"), "у editor нет правки текста"
        assert not ch.console_errors(), ch.console_errors()
        assert "code=" not in ch.eval("location.href")


def test_T43_edit_creates_version_2(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        v1 = _doc(c, did)
        new, _, _ = _edited(v1["document"])
        r = _put(c, did, 1, new)
        assert r.status_code in (200, 201), r.text
        v2 = _doc(c, did, 2)
        assert v2["status"] == "edited" and v2["snapshot_id"] == v1["snapshot_id"]
        assert _blocks(v2["document"], "kpi")[0]["value"] == 12345
        assert _doc(c, did, 1)["document"] == v1["document"], "версия 1 изменилась после правки"


def test_T44_concurrent_edits_conflict(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        new, _, _ = _edited(_doc(c, did)["document"])
        res = []
        barrier = threading.Barrier(2)

        def save():
            with _editor(svc) as cc:
                barrier.wait()
                res.append(_put(cc, did, 1, new))
        ts = [threading.Thread(target=save) for _ in range(2)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
        codes = sorted(r.status_code for r in res)
        assert codes[0] in (200, 201) and codes[1] == 409, [r.text for r in res]
        problem([r for r in res if r.status_code == 409][0], 409, "version_conflict")
        assert len(c.get(f"/v1/documents/{did}").json()["versions"]) == 2


def test_T45_invalid_document_and_overflow(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        doc = _doc(c, did)["document"]
        broken = copy.deepcopy(doc)
        broken["blocks"][0]["type"] = 42
        problem(_put(c, did, 1, broken), 422, "invalid_document")
        huge = copy.deepcopy(doc)
        kpi = _blocks(huge, "kpi")[0]
        kpi["text"] = "9" * 4000                                 # число без пробелов не переносится и не влезает
        body = problem(_put(c, did, 1, huge), 422, "layout_overflow")
        assert kpi["id"] in str(body), f"в ответе нет id блока {kpi['id']}: {body}"
        assert len(c.get(f"/v1/documents/{did}").json()["versions"]) == 1


def test_T46_edit_log_one_record_per_save(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        new, text, kpi = _edited(_doc(c, did)["document"])
        assert _put(c, did, 1, new).status_code in (200, 201)
        r = c.get(f"/v1/documents/{did}/edits")
    assert r.status_code == 200, r.text
    edits = r.json()["edits"]
    assert len(edits) == 1 and edits[0]["version"] == 2 and edits[0]["author"] and edits[0]["at"], edits
    by_block = {ch["block_id"]: ch for ch in edits[0]["changes"]}
    assert set(by_block) == {text["id"], kpi["id"]}, by_block.keys()
    num = by_block[kpi["id"]]
    assert num["had_fact"] is True and num["fact_link_broken"] is True, num
    assert num["before"] != num["after"]


@pytest.mark.parametrize("mode,marked", [("mark", True), ("none", False)])
def test_T47_layout_edits_mode(service_factory, mode, marked):
    svc = service_factory()
    pkg = sales_package().copy()
    pkg.files["report.yaml"]["layout"]["edits"] = mode
    svc.add_package(pkg)
    svc.start()
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        new, _, _ = _edited(_doc(c, did)["document"])
        assert _put(c, did, 1, new).status_code in (200, 201)
        html = c.get(f"/v1/documents/{did}/versions/2/html").text
        url = _open_page(svc, c, did)
        assert c.get(f"/v1/documents/{did}/edits").json()["edits"], "журнал правок пуст"
    with Chrome() as ch:
        ch.open(url)
        n = ch.eval("document.querySelectorAll('.nr-sheet [data-edited]').length")
    assert (n > 0) == marked, f"layout.edits={mode}: помеченных блоков на странице {n}"
    assert ("data-edited" in html) == marked, f"layout.edits={mode}: пометка в HTML версии не по настройке"


def test_T48_print_chromium_and_firefox_hint(svc):
    with _editor(svc) as c:
        did = document_id(svc.run_ok(c))
        url = _open_page(svc, c, did)
        url2 = _open_page(svc, c, did)
    with Chrome() as ch:
        ch.open(url)
        sheets = ch.eval("document.querySelectorAll('.nr-sheet').length")
        pdf = ch.pdf()
        assert pdf_page_count(pdf) == sheets, f"листов {sheets}, страниц PDF {pdf_page_count(pdf)}"
        boxes = re.findall(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)", pdf)
        assert boxes and all(abs(float(w) - 595.3) < 2 and abs(float(h) - 841.9) < 2 for w, h in boxes), boxes[:3]
        ch.eval("window.print = () => { window.__printed = true; }")
        ch.eval("document.querySelector('[data-part=\"print\"]').click()")
        assert ch.eval("window.__printed === true"), "кнопка печати не вызвала window.print в Chromium"
        assert not ch.eval("!!document.querySelector('[data-part=\"print-hint\"]')?.offsetParent"), \
            "в Chromium показана подсказка печати"
    with Chrome() as ch:
        target = ch.call("Target.createTarget", {"url": "about:blank"}, session=False)["targetId"]
        ch.session = ch.call("Target.attachToTarget", {"targetId": target, "flatten": True},
                             session=False)["sessionId"]
        ch.call("Network.setUserAgentOverride", {"userAgent": FIREFOX_UA})
        ch.call("Page.enable")
        ch.call("Runtime.enable")
        ch.call("Page.navigate", {"url": url2})
        wait_js(ch, "document.documentElement.dataset.reportReady === '1'", what="готовность страницы")
        ch.eval("window.print = () => { window.__printed = true; }")
        ch.eval("document.querySelector('[data-part=\"print\"]').click()")
        wait_js(ch, "!!document.querySelector('[data-part=\"print-hint\"]')?.offsetParent", timeout=10,
                what="подсказка печати в Firefox")
