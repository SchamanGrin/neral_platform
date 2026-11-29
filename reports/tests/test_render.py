"""Модульные тесты вехи 3: тема из токенов, порядок слоёв CSS, самодостаточность и повторяемость report.html."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from neral_reports import render


DOC = {"format_version": "1.0", "report": {"id": "x", "title": "Отчёт <x>", "package_hash": "h", "path": ""},
       "data": {}, "layout": {"page": {}}, "blocks": [], "render": {"theme": "default", "module_version": "0"}}


class Render(unittest.TestCase):
    def pkg(self, **files):
        d = Path(tempfile.mkdtemp())
        for k, v in files.items():
            (d / k).parent.mkdir(parents=True, exist_ok=True)
            (d / k).write_text(v, encoding="utf-8")
        return d

    def test_theme_override(self):
        d = self.pkg(**{"theme.tokens.json": json.dumps({"color": {"accent": {"$value": "#123456"}}})})
        v = render.theme_vars(d)
        self.assertEqual(v["--nr-color-accent"], "#123456")
        self.assertIn("--nr-font-body", v)

    def test_html_self_contained_and_ordered(self):
        d = self.pkg(**{"print.css": ".nr-report{--nr-color-accent:#654321}", "blocks/b.js": "export function render(){}"})
        html = render.build_html(DOC, d)
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("connect-src 'none'", html)
        self.assertNotRegex(html, r"""(src|href)=["']https?://""")
        self.assertLess(html.index("--nr-color-accent:#1f5fbf"), html.index("--nr-color-accent:#654321"))
        self.assertIn("&lt;x&gt;", html)
        self.assertEqual(html, render.build_html(DOC, d))

    def test_script_escape(self):
        doc = json.loads(json.dumps(DOC))
        doc["report"]["title"] = "</script><b>"
        html = render.build_html(doc, self.pkg())
        self.assertEqual(len(re.findall(r"</script><b>", html)), 0)


if __name__ == "__main__":
    unittest.main()
