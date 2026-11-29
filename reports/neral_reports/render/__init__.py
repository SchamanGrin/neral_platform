"""Визуальный слой (R30–R36): документ → самодостаточный `report.html` с листами A4.

Слои оформления: база модуля (`base.css`) → тема (токены DTCG → CSS-переменные `--nr-*`) → `print.css` пакета.
Всё встроено в файл (шрифты, сборка Vega, свои блоки и графики пакета), сеть закрыта CSP: страница открывается без
сервера и интернета и печатается из Chromium теми же листами.
"""

import base64
import copy
import html
import json
from importlib import resources
from pathlib import Path

from .. import __version__
from ..package import load_package, merge, resolve_layout

CSP = ("default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob:; style-src 'unsafe-inline'; "
       "font-src data:; img-src data: blob:; connect-src 'none'; base-uri 'none'; form-action 'none'")
VENDOR_JS = ("vega.min.js", "vega-lite.min.js", "vega-embed.min.js")
FONT_WEIGHTS = (400, 500, 600, 700)
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml", ".gif": "image/gif",
        ".webp": "image/webp", ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf"}


def _res(*parts) -> Path:
    return Path(str(resources.files("neral_reports").joinpath("render", *parts)))


def _flatten(tokens: dict, prefix=(), inherited_type=None) -> dict:
    out = {}
    t = tokens.get("$type", inherited_type)
    for k, v in tokens.items():
        if k.startswith("$"):
            continue
        if isinstance(v, dict) and "$value" in v:
            out["--nr-" + "-".join(prefix + (k,))] = str(v["$value"])
        elif isinstance(v, dict):
            out.update(_flatten(v, prefix + (k,), t))
    return out


def theme_vars(pkg_dir: Path, theme: str = "default") -> dict:
    base = json.loads(_res(f"theme.{theme}.tokens.json").read_text(encoding="utf-8")) \
        if _res(f"theme.{theme}.tokens.json").is_file() else \
        json.loads(_res("theme.default.tokens.json").read_text(encoding="utf-8"))
    own = pkg_dir / "theme.tokens.json"
    if own.is_file():
        base = merge(base, json.loads(own.read_text(encoding="utf-8")))
    return _flatten(base)


def _data_uri(p: Path) -> str:
    return f"data:{MIME.get(p.suffix.lower(), 'application/octet-stream')};base64," + \
        base64.b64encode(p.read_bytes()).decode()


def _fonts(pkg_dir: Path) -> str:
    out = []
    for w in FONT_WEIGHTS:
        for sub, rng in (("latin", "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+2000-206F, "
                                   "U+2074, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD"),
                         ("cyrillic", "U+0301, U+0400-045F, U+0490-0491, U+04B0-04B1, U+2116")):
            f = _res("vendor", "fonts", f"golos-text-{sub}-{w}-normal.woff2")
            if f.is_file():
                out.append(f"@font-face{{font-family:'Golos Text';font-style:normal;font-weight:{w};font-display:block;"
                           f"src:url({_data_uri(f)}) format('woff2');unicode-range:{rng};}}")
    for f in sorted((pkg_dir / "fonts").glob("*")) if (pkg_dir / "fonts").is_dir() else []:
        if f.suffix.lower() in (".woff2", ".woff", ".ttf"):
            family = f.stem.split("-")[0]
            out.append(f"@font-face{{font-family:'{family}';font-display:block;src:url({_data_uri(f)});}}")
    return "\n".join(out)


def _package_assets(pkg_dir: Path) -> dict:
    blocks = {p.stem: p.read_text(encoding="utf-8") for p in sorted((pkg_dir / "blocks").glob("*.js"))} \
        if (pkg_dir / "blocks").is_dir() else {}
    charts = {p.name[:-len(".vl.json")]: json.loads(p.read_text(encoding="utf-8"))
              for p in sorted((pkg_dir / "charts").glob("*.vl.json"))} if (pkg_dir / "charts").is_dir() else {}
    assets = {p.name: _data_uri(p) for p in sorted((pkg_dir / "assets").glob("*")) if p.is_file()} \
        if (pkg_dir / "assets").is_dir() else {}
    return {"blocks": blocks, "charts": charts, "assets": assets}


EDITS = ("mark", "footnote", "none")
# Пометка правленых блоков (F6): стиль попадает в страницу только при показе правок — при `none` в HTML нет ни
# стиля, ни атрибута пометки.
EDITS_CSS = """.nr-report [data-edited]{position:relative;}
.nr-report [data-edited="mark"]{box-shadow:-1.6mm 0 0 -0.9mm var(--nr-color-accent);}
.nr-report [data-edited="footnote"]::after{content:"*";position:absolute;top:0;right:-2.5mm;
  font-size:var(--nr-size-small);color:var(--nr-color-muted);}
.nr-edits-note{font-size:var(--nr-size-small);color:var(--nr-color-muted);}"""


def edits_mode(pkg_dir: Path) -> str:
    """`report.yaml → layout.edits` пакета: показ правок в листах и печати; по умолчанию — пометка."""
    try:
        rep = load_package(pkg_dir).report or {}
    except Exception:  # noqa: BLE001
        rep = {}
    mode = resolve_layout(rep.get("layout")).get("edits", "mark")
    return mode if mode in EDITS else "mark"


def _json_script(id_: str, obj) -> str:
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True).replace("</", "<\\/")
    return f'<script type="application/json" id="{id_}">{text}</script>'


def build_html(doc: dict, pkg_dir: Path, csp: str = CSP, extra: str = "") -> str:
    """`csp` и `extra` (разметка и скрипты в конце `body`) — для страницы сервиса; файл механизма — без них."""
    pkg_dir = Path(pkg_dir)
    edits = edits_mode(pkg_dir)
    shown = edits != "none" and any(b.get("edited") for b in doc.get("blocks", []))
    theme = (doc.get("render") or {}).get("theme") or "default"
    vars_ = theme_vars(pkg_dir, theme)
    theme_css = ".nr-report{" + "".join(f"{k}:{v};" for k, v in sorted(vars_.items())) + "}"
    own_css = (pkg_dir / "print.css").read_text(encoding="utf-8") if (pkg_dir / "print.css").is_file() else ""
    if (doc.get("layout", {}).get("page") or {}).get("orientation") == "landscape":
        theme_css += "\n@page{size:A4 landscape;margin:0}"
    vendor = "\n".join(_res("vendor", "js", n).read_text(encoding="utf-8").replace("</script", "<\\/script")
                       for n in VENDOR_JS)
    page_js = _res("page.js").read_text(encoding="utf-8")
    title = html.escape(doc.get("report", {}).get("title") or "Отчёт")
    return "\n".join([
        "<!doctype html>",
        '<html lang="ru"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">',
        '<meta name="referrer" content="no-referrer">',
        f'<meta name="generator" content="neral-reports {__version__}">',
        f"<title>{title}</title>",
        "<style>", _fonts(pkg_dir), "</style>",
        "<style>", _res("base.css").read_text(encoding="utf-8"), "</style>",
        "<style>", theme_css, "</style>",
        "<style>", EDITS_CSS if shown else "", "</style>",
        "<style>", own_css, "</style>",
        "</head><body>",
        '<main class="nr-report"></main>',
        _json_script("nr-doc", doc),
        _json_script("nr-pkg", dict(_package_assets(pkg_dir), edits=edits)),
        "<script>", vendor, "</script>",
        "<script>", page_js, "</script>",
        extra,
        "</body></html>",
    ])


def warnings_for(doc: dict, pkg_dir: Path) -> list:
    out = []
    r = doc.get("render") or {}
    if r.get("module_version") and r["module_version"] != __version__:
        out.append({"code": "render_changed", "message": f"модуль {r['module_version']} → {__version__}: вид мог измениться"})
    try:
        h = load_package(pkg_dir).hash()
    except Exception:  # noqa: BLE001
        h = None
    if r.get("package_hash") and h and h != r["package_hash"]:
        out.append({"code": "render_changed", "message": "пакет изменился после прогона: вид мог измениться"})
    return out


def render_dir(run_dir: Path, out_dir: Path | None = None, package: Path | None = None) -> dict:
    run_dir = Path(run_dir)
    doc = json.loads((run_dir / "document.json").read_text(encoding="utf-8"))
    pkg_dir = Path(package) if package else Path(doc["report"]["path"])
    out = Path(out_dir) if out_dir else run_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.html").write_text(build_html(copy.deepcopy(doc), pkg_dir), encoding="utf-8")
    return {"out": str(out), "html": str(out / "report.html"), "warnings": warnings_for(doc, pkg_dir), "doc": doc}
