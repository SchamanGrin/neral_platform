"""Визуальный слой: HTML-листы A4, переопределение темы и CSS, графики, свои блоки, раскладка, проверка вёрстки,
картинки листов, повторяемость, печать (A20–A30). Страница проверяется в `chrome-headless-shell` (`lib/chrome.py`)."""

import json
import re
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lib import llm_stub as ls
from lib.chrome import Chrome, pdf_page_count
from report_engine_kit import default_scenario, load
from report_engine_pkgs import LAYOUT, good_write, sales_package

pytestmark = pytest.mark.local

A4 = (793.7, 1122.5)  # 210 × 297 мм при 96 точках на дюйм

BLOCKS_JS = """
const sheets = [...document.querySelectorAll('.nr-sheet')];
return [...document.querySelectorAll('[data-block-id]')].map(el => {
  const s = el.closest('.nr-sheet'); const r = el.getBoundingClientRect(); const sr = s ? s.getBoundingClientRect() : null;
  return {id: el.dataset.blockId, type: el.dataset.blockType, part: el.dataset.blockPart || null,
          sheet: sheets.indexOf(s), text: el.innerText,
          rect: [r.left, r.top, r.right, r.bottom], sheetRect: sr && [sr.left, sr.top, sr.right, sr.bottom]};
});
"""


def vis_package(**files):
    """Синтетический пакет с явными id блоков макета; дополнительные файлы — аргументами."""
    p = sales_package().copy()
    layout = json.loads(json.dumps(LAYOUT))
    layout["sections"][0]["blocks"][0]["id"] = "kpi_total"
    layout["sections"][0]["blocks"][1]["id"] = "kpi_delta"
    p.files["report.yaml"]["layout"] = layout
    p.files.update(files)
    return p


def open_report(r):
    c = Chrome().__enter__()
    try:
        c.open(f"file://{r.outdir / 'report.html'}")
    except Exception:
        c.__exit__(None, None, None)
        raise
    return c


@pytest.fixture
def chrome_pages():
    opened = []

    def make(r):
        c = open_report(r)
        opened.append(c)
        return c
    yield make
    for c in opened:
        c.__exit__(None, None, None)


def sheets(c):
    return c.js("return [...document.querySelectorAll('.nr-sheet')].map(e => {const r = e.getBoundingClientRect();"
                " return [r.width, r.height];})")


def lint(runner, r, *extra):
    return runner.cli("lint", str(r.outdir), "--json", *extra)


# --- A20 --------------------------------------------------------------------------------------------------------

def test_T40_report_html_sheets(runner, chrome_pages):
    """A20: report.html без сети — листы A4, все блоки документа на листах, значения фактов, «стр. N из M»."""
    r = runner.run(runner.package(vis_package()))
    assert r.code == 0, r.describe()
    assert (r.outdir / "report.html").is_file(), "run не создал report.html"
    c = chrome_pages(r)
    assert c.ready_state == "1", "раскладка завершилась ошибкой"
    sz = sheets(c)
    assert sz and all(abs(w - A4[0]) < 1 and abs(h - A4[1]) < 1 for w, h in sz), sz
    dom = c.js(BLOCKS_JS)
    on_sheet = {b["id"] for b in dom if b["sheet"] >= 0}
    doc_ids = {b["id"] for b in load(r.outdir / "document.json")["blocks"]}
    assert doc_ids <= on_sheet, f"блоки вне листов: {doc_ids - on_sheet}"
    kpi = next(b for b in dom if b["id"] == "kpi_total")
    assert "400" in kpi["text"].replace(" ", " ").replace(" ", ""), kpi["text"]
    footers = c.js("return [...document.querySelectorAll('.nr-sheet__footer')].map(e => e.innerText)")
    assert len(footers) == len(sz), "не у каждого листа колонтитул"
    for i, t in enumerate(footers, 1):
        m = re.search(r"стр\.\s*(\d+)\s*из\s*(\d+)", t)
        assert m and int(m.group(1)) == i and int(m.group(2)) == len(sz), t
    assert [u for u in c.requests() if not u.startswith(("file:", "data:", "blob:"))] == [], "страница ходит в сеть"
    assert c.console_errors() == [], c.console_errors()


# --- A21, A22 ---------------------------------------------------------------------------------------------------

TOKENS = {"color": {"accent": {"$type": "color", "$value": "#123456"}}}


def accent(c):
    return c.js("return getComputedStyle(document.querySelector('.nr-report'))"
                ".getPropertyValue('--nr-color-accent').trim()")


def test_T41_theme_tokens_override(runner, chrome_pages):
    """A21: токены пакета перекрывают тему модуля; без файла — значение темы default."""
    base = runner.run(runner.package(vis_package(), "base"))
    assert base.code == 0, base.describe()
    default = accent(chrome_pages(base))
    assert default and default.lower() != "#123456", default
    r = runner.run(runner.package(vis_package(**{"theme.tokens.json": TOKENS}), "themed"))
    assert r.code == 0, r.describe()
    assert accent(chrome_pages(r)).lower() == "#123456"


def test_T42_package_css_wins(runner, chrome_pages):
    """A22: print.css пакета перекрывает базу и тему (порядок подключения) и применяется к заголовкам разделов."""
    css = (".nr-report { --nr-color-accent: #654321; }\n"
           "html body .nr-report h2[data-block-type=\"heading\"] { font-size: 31px; }\n")
    r = runner.run(runner.package(vis_package(**{"theme.tokens.json": TOKENS, "print.css": css})))
    assert r.code == 0, r.describe()
    c = chrome_pages(r)
    assert accent(c).lower() == "#654321", "CSS пакета не перекрыл токены темы"
    sizes = c.js("return [...document.querySelectorAll('.nr-report h2[data-block-type=\"heading\"]')]"
                 ".map(e => getComputedStyle(e).fontSize)")
    assert sizes and set(sizes) == {"31px"}, sizes


# --- A23 --------------------------------------------------------------------------------------------------------

CUSTOM_CHART = {
    "$schema": "https://vega.github.io/schema/vega-lite/v6.json",
    "data": {"name": "facts"}, "mark": "bar", "width": 300, "height": 120,
    "encoding": {"x": {"field": "key", "type": "nominal"}, "y": {"field": "value", "type": "quantitative"}},
}


def test_T43_charts(runner, chrome_pages):
    """A23: свой график Vega-Lite и пресеты bar / waterfall → SVG в блоках; данные — факты документа."""
    p = vis_package(**{"charts/contrib.vl.json": CUSTOM_CHART})
    refs = ["by_segment.contrib.A", "by_segment.contrib.B"]
    p.files["report.yaml"]["layout"]["sections"][1]["blocks"][:0] = [
        {"id": "ch_custom", "type": "chart", "props": {"spec": "contrib"}, "refs": refs},
        {"id": "ch_bar", "type": "chart", "props": {"preset": "bar", "x": "key", "y": "value"}, "refs": refs},
        {"id": "ch_wf", "type": "chart", "props": {"preset": "waterfall", "x": "key", "y": "value"}, "refs": refs},
    ]
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    c = chrome_pages(r)
    svg = c.js("return Object.fromEntries(['ch_custom','ch_bar','ch_wf'].map(id => {"
               " const s = document.querySelector(`[data-block-id=\"${id}\"] svg`);"
               " return [id, s ? s.getBoundingClientRect().width : 0]; }))")
    assert all(w > 0 for w in svg.values()), f"нет SVG графика: {svg}"
    for bid in ("ch_custom", "ch_bar", "ch_wf"):
        labels = c.js(f"return document.querySelector('[data-block-id={bid}] svg').textContent")
        assert "contrib.A" in labels and "contrib.B" in labels, f"{bid}: подписи категорий не из фактов блока"
    assert c.console_errors() == [], c.console_errors()


# --- A24 --------------------------------------------------------------------------------------------------------

class Hits:
    def __init__(self):
        self.n = 0
        hits = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.n += 1
                self.send_response(200)
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.srv.server_address[1]}/leak"


def test_T44_custom_blocks(runner, chrome_pages):
    """A24: свой блок рисуется; внешний запрос блокируется и виден lint; падающий блок — плашка, lint видит."""
    hits = Hits()
    try:
        p = vis_package(**{
            "blocks/ok.js": "export function render(el, data, ctx) { el.textContent = 'E2E-CUSTOM-OK'; }\n",
            "blocks/net.js": ("export function render(el, data, ctx) { el.textContent = 'net';"
                              f" fetch('{hits.url}').catch(() => {{}}); new Image().src = '{hits.url}?img'; }}\n"),
            "blocks/bad.js": "export function render(el, data, ctx) { throw new Error('e2e-block-boom'); }\n",
        })
        p.files["report.yaml"]["layout"]["sections"][1]["blocks"][:0] = [
            {"id": "c_ok", "type": "custom:ok"}, {"id": "c_net", "type": "custom:net"},
            {"id": "c_bad", "type": "custom:bad"}]
        r = runner.run(runner.package(p))
        assert r.code == 0, r.describe()
        c = chrome_pages(r)
        dom = {b["id"]: b for b in c.js(BLOCKS_JS)}
        assert "E2E-CUSTOM-OK" in dom["c_ok"]["text"]
        err = c.js("const e = document.querySelector('[data-block-id=\"c_bad\"] .nr-block-error'); "
                   "return e ? e.innerText : null")
        assert err and "c_bad" in err, f"нет плашки ошибки блока: {err}"
        assert len(sheets(c)) >= 1 and dom["kpi_total"]["sheet"] >= 0, "падающий блок сломал остальные листы"
        assert hits.n == 0, "свой блок достучался до внешнего адреса"
        lr = lint(runner, r)
        issues = lr.json["issues"]
        assert any(i["rule"] == "external_request" and i.get("block") in ("c_net", None) for i in issues), issues
        assert any(i["rule"] == "console_error" and i.get("block") == "c_bad" for i in issues), issues
        assert lr.code == 1, lr.describe()
    finally:
        hits.srv.shutdown()


# --- A25 --------------------------------------------------------------------------------------------------------

LONG_TOOL = '''

@tool
def long_table(q: Query, note: str) -> Facts:
    """Длинная таблица для проверки переноса по листам.

    Args:
        note: любая строка.
    """
    rows = [{"Позиция": "Позиция " + str(i), "Значение": i * 7} for i in range(120)]
    return Facts().add("rows", len(rows)).table(rows, key=["Позиция"])


@tool
def dup_table(q: Query, note: str) -> Facts:
    """Таблица с повтором ключа.

    Args:
        note: любая строка.
    """
    return Facts().table([{"k": "a", "v": 1}, {"k": "a", "v": 2}], key=["k"])


@tool
def nokey_table(q: Query, note: str) -> Facts:
    """Таблица с числами без ключа.

    Args:
        note: любая строка.
    """
    return Facts().table([{"k": "a", "v": 1}])


@tool
def text_number_table(q: Query, note: str) -> Facts:
    """Число строкой вне ключа.

    Args:
        note: любая строка.
    """
    return Facts().table([{"k": "a", "note": "Итого 9000", "v": 1}], key=["k"])
'''

SENTENCE = ("Сегменты показали разную динамику, и методика предписывает рассматривать вклад каждого из них отдельно, "
            "сопоставляя изменение суммы с изменением структуры продаж и учитывая сезонность периода. ")


def long_write(facts):
    w = good_write(facts)
    w["sections"][0]["paragraphs"] += [{"text": SENTENCE * 3, "claims": [0]} for _ in range(40)]
    return w


def test_T45_pagination(runner, llm, chrome_pages):
    """A25: длинный текст и таблица идут по листам; блоки не пересекают границы; разрыв соблюдён; шапка таблицы
    повторяется; заголовок не последний на листе."""
    p = vis_package()
    p.files["tools.py"] += LONG_TOOL
    rep = p.files["report.yaml"]
    rep["prepare"].append({"as": "long", "tool": "long_table", "args": {"note": "x"}})
    rep["layout"]["sections"][1]["blocks"][:0] = [{"type": "page_break"}]
    rep["layout"]["sections"][1]["blocks"].append({"id": "tbl", "type": "table", "table": "long"})
    runner.stub = llm(lambda req: ls.answer(long_write(req.facts())) if req.step == "write" else default_scenario(req))
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    c = chrome_pages(r)
    dom = c.js(BLOCKS_JS)
    n = len(sheets(c))
    assert n >= 3, f"листов {n}: длинный текст и таблица должны занять несколько листов"
    for b in dom:
        assert b["sheet"] >= 0, f"блок {b['id']} вне листа"
        l, t, rr, bb = b["rect"]
        sl, st, sr, sb = b["sheetRect"]
        assert l >= sl - 0.5 and t >= st - 0.5 and rr <= sr + 0.5 and bb <= sb + 0.5, f"блок {b['id']} выходит за лист"
    heading = next(b for b in dom if b["type"] == "heading" and "Факторы" in b["text"])
    first_on_sheet = min((b for b in dom if b["sheet"] == heading["sheet"]), key=lambda b: b["rect"][1])
    assert first_on_sheet["id"] == heading["id"], "ручной разрыв не перенёс раздел на новый лист"
    parts = c.js("return [...document.querySelectorAll('[data-block-id=\"tbl\"] thead')].map(e => e.innerText.trim())")
    assert len(parts) >= 2 and len(set(parts)) == 1 and parts[0], f"шапка таблицы не повторяется: {parts}"
    rows = c.js("return [...document.querySelectorAll('[data-block-id=tbl] tbody tr')].map(tr => ({"
                "key: tr.dataset.rowKey, cells: [...tr.querySelectorAll('td')].map(td => td.dataset.factId || null)}))")
    facts = {f["id"]: f for f in load(r.outdir / "facts.json")}
    assert len(rows) == 120, f"строк таблицы на листах: {len(rows)}"
    seen = set()
    for row in rows:
        i = int(json.loads(row["key"])[0].split()[-1])
        fids = [fid for fid in row["cells"] if fid]
        assert len(fids) == 1 and fids[0] in facts, f"строка {i}: числовая ячейка без своего факта: {row}"
        assert float(str(facts[fids[0]]["value"])) == i * 7, f"строка {i}: значение факта не то"
        seen.add(fids[0])
    assert len(seen) == 120, "числовые ячейки ссылаются на общие факты"
    for s in range(n):
        on = sorted((b for b in dom if b["sheet"] == s), key=lambda b: b["rect"][3])
        if on:
            assert on[-1]["type"] != "heading", f"заголовок последний на листе {s + 1}"


@pytest.mark.parametrize("tool", ["dup_table", "nokey_table", "text_number_table"])
def test_T45b_bad_tables(runner, tool):
    """A25: таблица с повтором ключа, без ключа или с числом строкой вне ключа → tool_error."""
    p = vis_package()
    p.files["tools.py"] += LONG_TOOL
    p.files["report.yaml"]["prepare"].append({"as": "bad", "tool": tool, "args": {"note": "x"}})
    r = runner.run(runner.package(p))
    assert r.code == 1 and r.json["code"] == "tool_error", r.describe()


# --- A26 --------------------------------------------------------------------------------------------------------

def test_T46_lint(runner):
    """A26: чистый пакет → ok; раздутый блок → overflow; бледный текст → contrast; пустой лист → empty_page."""
    clean = runner.run(runner.package(vis_package(), "clean"))
    assert clean.code == 0, clean.describe()
    lr = lint(runner, clean)
    assert lr.code == 0 and lr.json["ok"] is True and lr.json["issues"] == [], lr.describe()

    cases = {
        "overflow": vis_package(**{"print.css": '[data-block-id="kpi_total"] { height: 400mm; }\n'}),
        "contrast": vis_package(**{"print.css": '[data-block-id="kpi_total"], [data-block-id="kpi_total"] * '
                                                '{ color: #f7f7f7 !important; background: #ffffff !important; }\n'}),
    }
    empty = vis_package()
    empty.files["report.yaml"]["layout"]["sections"][1]["blocks"][:0] = [{"type": "page_break"},
                                                                         {"type": "page_break"}]
    cases["empty_page"] = empty
    for rule, pkg in cases.items():
        r = runner.run(runner.package(pkg, rule))
        assert r.code == 0, r.describe()
        lr = lint(runner, r)
        assert lr.code == 1, lr.describe()
        hit = [i for i in lr.json["issues"] if i["rule"] == rule]
        assert hit, f"lint не нашёл {rule}: {lr.json['issues']}"
        for k in ("rule", "severity", "block", "page", "detail", "hint"):
            assert k in hit[0], f"нет поля {k}: {hit[0]}"
        if rule in ("overflow", "contrast"):
            assert any(i["block"] == "kpi_total" for i in hit), hit


# --- A27 --------------------------------------------------------------------------------------------------------

def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n", f"{path} — не PNG"
    return struct.unpack(">II", head[16:24])


def test_T47_png_pages(runner):
    """A27: render --png — картинка на каждый лист, пропорции A4; без браузера — render_unavailable, HTML есть."""
    r = runner.run(runner.package(vis_package()))
    assert r.code == 0, r.describe()
    out = runner.tmp / "png"
    rr = runner.cli("render", str(r.outdir), "--out", str(out), "--png", "--json")
    assert rr.code == 0, rr.describe()
    pages = rr.json["pages"]
    pngs = sorted((out / "pages").glob("page-*.png"))
    assert len(pngs) == pages and pages >= 1, (pages, pngs)
    for p in pngs:
        w, h = png_size(p)
        assert abs(w / h - 210 / 297) < 0.01, f"{p.name}: {w}×{h} — не A4"
    out2 = runner.tmp / "nochrome"
    rr = runner.cli("render", str(r.outdir), "--out", str(out2), "--png", "--json",
                    env=runner.env(REPORTS_CHROME=str(runner.tmp / "no-such-chrome")))
    assert rr.code == 2 and rr.json["code"] == "render_unavailable", rr.describe()
    assert (out2 / "report.html").is_file()


# --- A28 --------------------------------------------------------------------------------------------------------

def test_T48_render_repeatable(runner):
    """A28: render дважды → report.html побайтно равны; после правки CSS пакета — предупреждение render_changed."""
    pkg = runner.package(vis_package(**{"print.css": ".nr-report { }\n"}))
    r = runner.run(pkg)
    assert r.code == 0, r.describe()
    a, b = runner.tmp / "ra", runner.tmp / "rb"
    for out in (a, b):
        rr = runner.cli("render", str(r.outdir), "--out", str(out), "--json")
        assert rr.code == 0, rr.describe()
    assert (a / "report.html").read_bytes() == (b / "report.html").read_bytes(), "render не повторяем"
    (pkg / "print.css").write_text(".nr-report h2 { letter-spacing: 1px; }\n", encoding="utf-8")
    rr = runner.cli("render", str(r.outdir), "--out", str(runner.tmp / "rc"), "--json")
    assert rr.code == 0, rr.describe()
    assert any(w["code"] == "render_changed" for w in rr.json.get("warnings", [])), rr.describe()


# --- A29 --------------------------------------------------------------------------------------------------------

def test_T49_print_matches_sheets(runner, chrome_pages):
    """A29: печать в PDF из Chromium → страниц столько же, сколько листов на экране."""
    p = vis_package()
    p.files["report.yaml"]["layout"]["sections"][1]["blocks"][:0] = [{"type": "page_break"}]
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    c = chrome_pages(r)
    n = len(sheets(c))
    assert n >= 2
    pdf = runner.tmp / "out.pdf"
    pdf.write_bytes(c.pdf())
    assert pdf_page_count(pdf.read_bytes()) == n
    import shutil
    import subprocess
    assert shutil.which("pdftotext"), "нет pdftotext (poppler-utils) для проверки текста страниц PDF"
    for i in range(1, n + 1):
        text = subprocess.run(["pdftotext", "-f", str(i), "-l", str(i), str(pdf), "-"],
                              capture_output=True, text=True).stdout
        assert re.search(rf"стр\.\s*{i}\s*из\s*{n}", text), f"страница {i} PDF пуста или не своя: {text[:200]!r}"
        if i == 2:
            assert "Факторы" in text, "раздел после разрыва не попал на вторую страницу PDF"


# --- A30 --------------------------------------------------------------------------------------------------------

def test_T50_skill_design_loop(runner):
    """A30: скилл описывает минимальный путь и цикл render --png → lint; команды отвечают на --help."""
    import os
    from pathlib import Path
    repo = Path(os.environ["REPORTS_REPO"]).resolve()
    md = repo / "skills" / "create-ai-report" / "SKILL.md"
    assert md.is_file(), f"нет {md}"
    text = md.read_text(encoding="utf-8")
    for needle in ("render --png", "lint", "--source", "--table"):
        assert needle in text, f"в скилле нет «{needle}»"
    for cmd in ("render", "lint"):
        h = runner.cli(cmd, "--help")
        assert h.code == 0, h.describe()


# --- A39 --------------------------------------------------------------------------------------------------------

def test_T51_unverified_number_warning(runner):
    """A39: свой блок показывает число не из фактов → предупреждение unverified_number, ok остаётся true."""
    p = vis_package(**{"blocks/made_up.js":
                       "export function render(el, data, ctx) { el.textContent = 'Итого: 98765'; }\n"})
    p.files["report.yaml"]["layout"]["sections"][1]["blocks"][:0] = [{"id": "c_num", "type": "custom:made_up"}]
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    lr = lint(runner, r)
    assert lr.code == 0 and lr.json["ok"] is True, lr.describe()
    warn = [i for i in lr.json["issues"] if i["rule"] == "unverified_number"]
    assert warn and all(i["severity"] == "warning" for i in warn), lr.json["issues"]
    assert {i["block"] for i in warn} == {"c_num"}, f"предупреждение не только у своего блока: {warn}"
