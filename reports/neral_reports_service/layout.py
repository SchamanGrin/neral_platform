"""Проверка раскладки правленой версии (R26, R30): листы механизма в `chrome-headless-shell` у исполнителя.

Обрезание — правила `lint` механизма (`overflow`, `clipped`, `off_page`, `overlap`) и содержимое, вышедшее за
рамку своего блока (длинное число без переносов растягивает строку KPI за поле листа, а сам блок остаётся в
поле). Ошибкой считаются только правленые блоки: прочие — как их выпустил прогон.
"""

import json
import tempfile
from pathlib import Path

from neral_reports.browser import Chrome
from neral_reports.render import build_html

RULES = ("overflow", "clipped", "off_page", "overlap")

CONTENT_OVERFLOW = """((ids) => {
  const sheets = [...document.querySelectorAll('.nr-sheet')];
  const out = [];
  for (const e of document.querySelectorAll('[data-block-id]')) {
    if (!ids.includes(e.dataset.blockId)) continue;
    const dx = e.scrollWidth - e.clientWidth, dy = e.scrollHeight - e.clientHeight;
    if (dx > 1 || dy > 1) out.push({rule: 'overflow', block: e.dataset.blockId,
      page: sheets.indexOf(e.closest('.nr-sheet')) + 1,
      detail: 'содержимое выходит за блок на ' + Math.round(Math.max(dx, dy)) + ' px'});
  }
  return out;
})"""


def check(doc: dict, pkg_dir: Path, blocks: list[str]) -> list[dict]:
    """Нарушения раскладки у блоков `blocks`: [{rule, block, page, detail}]."""
    with tempfile.TemporaryDirectory(prefix="nr-layout-") as tmp:
        page = Path(tmp) / "report.html"
        page.write_text(build_html(doc, pkg_dir), encoding="utf-8")
        with Chrome() as c:
            state = c.open(page)
            if state == "error":
                return [{"rule": "layout_error", "block": None, "page": None, "detail": "раскладка листов не удалась"}]
            issues = [i for i in c.eval("window.__nrLint()") or [] if i.get("rule") in RULES]
            issues += c.eval(f"{CONTENT_OVERFLOW}({json.dumps(blocks)})") or []
    seen, out = set(), []
    for i in issues:
        key = (i.get("rule"), i.get("block"))
        if i.get("block") in blocks and key not in seen:
            seen.add(key)
            out.append({k: i.get(k) for k in ("rule", "block", "page", "detail")})
    return out
