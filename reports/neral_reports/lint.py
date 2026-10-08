"""`report lint` (R37): проверка отрисованных листов в браузере — переполнение, обрезка, наложения, выход за лист,
контраст, пустые листы, висячие заголовки, внешние запросы, ошибки консоли, подмена шрифта; числа не из фактов —
предупреждение. Ответ — `{ok, issues: [{rule, severity, block, page, detail, hint}]}`."""

import re
from pathlib import Path

from .browser import Chrome

HINTS = {
    "external_request": "свой блок или график не обращается к сети: данные — только из документа",
    "console_error": "исправьте ошибку в своём блоке или графике",
    "font_fallback": "шрифт темы не загрузился — проверьте fonts/ пакета и имя семейства в токенах",
}


def sheets_info(c: Chrome) -> dict:
    return c.eval("""(() => { const sh = [...document.querySelectorAll('.nr-sheet')];
      return {pages: sh.length, rects: sh.map(s => { const r = s.getBoundingClientRect();
                 return {x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height}; }),
              blocks: [...document.querySelectorAll('[data-block-id]')].map(e => ({id: e.dataset.blockId,
                 page: sh.indexOf(e.closest('.nr-sheet')) + 1}))}; })()""")


def lint(html: Path) -> dict:
    issues = []
    with Chrome() as c:
        state = c.open(html)
        if state == "error":
            issues.append({"rule": "console_error", "block": None, "page": None, "detail": "раскладка листов не удалась",
                           "hint": HINTS["console_error"]})
        issues += [dict(i, severity=i.get("severity", "error")) for i in (c.eval("window.__nrLint()") or [])]
        block_errors = c.eval("window.__nrBlockErrors") or []
        for be in block_errors:
            issues.append({"rule": "console_error", "block": be["block"], "page": None,
                           "detail": be["message"], "hint": HINTS["console_error"]})
        attributed = {be["message"] for be in block_errors}
        for msg in c.console_errors():
            if msg.startswith("[nr-block ") or any(a in msg for a in attributed):
                continue
            rule = "external_request" if re.search(r"Content Security Policy|Refused to (connect|load)", msg) \
                else "console_error"
            issues.append({"rule": rule, "block": None, "page": None, "detail": msg[:300], "hint": HINTS[rule]})
        for v in c.eval("window.__nrViolations") or []:
            issues.append({"rule": "external_request", "block": None, "page": None,
                           "detail": f"заблокирован запрос {v['uri']} ({v['directive']})", "hint": HINTS["external_request"]})
        for u in c.requests():
            if not u.startswith(("file:", "data:", "blob:", "about:")):
                issues.append({"rule": "external_request", "block": None, "page": None, "detail": f"запрос {u}",
                               "hint": HINTS["external_request"]})
        fam = c.eval("getComputedStyle(document.querySelector('.nr-report')).fontFamily.split(',')[0].trim()")
        if fam and not c.eval(f"document.fonts.check('12px ' + {fam!r})"):
            issues.append({"rule": "font_fallback", "block": None, "page": None, "detail": f"шрифт {fam} не загружен",
                           "hint": HINTS["font_fallback"]})
    for i in issues:
        i.setdefault("severity", "error")
        i.setdefault("hint", "")
    ok = not any(i["severity"] == "error" for i in issues)
    return {"ok": ok, "issues": issues}


def png_pages(html: Path, out_dir: Path, scale: float = 1.5) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("page-*.png"):
        old.unlink()
    with Chrome() as c:
        c.open(html)
        info = sheets_info(c)
        for i, r in enumerate(info["rects"], 1):
            (out_dir / f"page-{i}.png").write_bytes(c.screenshot(r, scale))
    return info
