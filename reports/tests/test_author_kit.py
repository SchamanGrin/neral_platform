"""Модульные тесты author-workspace: комплект знаний согласован с CLI (R31), коды `errors.md` — с механизмом и
сервисом, путь автора без DSN (R22), объёмы (R26, R27), образцы проходят `validate` (R30), поставка детерминирована
(R4), каталог настроек и файл ключей (R8)."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from neral_reports import cli, codes, workspace
from neral_reports.validate import validate

KIT = workspace.KIT
SKILL = KIT / "skill" / workspace.SKILL
CMD_RE = re.compile(r"report ([a-z][a-z-]*)((?:\s+(?:--[a-z][a-z-]*|[^\s`|]+))*)")


def kit_texts() -> dict[str, str]:
    out = {n: (KIT / n).read_text(encoding="utf-8") for n in ("AGENTS.md", "CLAUDE.md")}
    for p in sorted(SKILL.rglob("*.md")):
        out[str(p.relative_to(KIT))] = p.read_text(encoding="utf-8")
    return out


def help_of(cmd: str) -> str | None:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        try:
            cli.parser().parse_args([cmd, "--help"])
        except SystemExit as e:
            if e.code != 0:
                return None
    return buf.getvalue()


class KitMatchesCli(unittest.TestCase):
    def test_commands_and_flags_exist(self):
        """R31: каждая `report <команда>` и её флаги из комплекта есть в `report <команда> --help`."""
        pairs: dict[str, set[str]] = {}
        for body in kit_texts().values():
            for m in CMD_RE.finditer(body):
                pairs.setdefault(m.group(1), set()).update(re.findall(r"--[a-z][a-z-]*", m.group(2)))
        self.assertTrue({"init", "login", "sources", "tables", "profile", "new", "draft", "status", "open",
                         "publish", "versions", "doctor", "tools", "presets", "schema", "explain"} <= set(pairs),
                        sorted(pairs))
        bad = []
        for cmd, flags in sorted(pairs.items()):
            h = help_of(cmd)
            if h is None:
                bad.append(f"report {cmd}: нет команды")
                continue
            bad += [f"report {cmd} {f}" for f in sorted(flags) if f != "--help" and f not in h]
        self.assertEqual(bad, [])

    def test_errors_md_equals_codes(self):
        """R31: таблица `errors.md` — ровно коды `codes.CODES`, и `explain` знает каждый."""
        text = (SKILL / "references" / "errors.md").read_text(encoding="utf-8")
        listed = set(re.findall(r"^\|\s*`([a-z][a-z0-9_]+)`", text, re.M))
        self.assertEqual(listed, set(codes.CODES))
        for c in listed:
            self.assertIsNotNone(codes.explain(c), c)

    def test_service_codes_are_explained(self):
        """Коды, которые сервис отдаёт автору (`Problem(..., "<код>")`), есть в `codes.CODES`."""
        root = Path(__file__).resolve().parents[1] / "neral_reports_service"
        used = set()
        for f in ("author.py", "api.py", "author_web.py", "worker.py"):
            src = (root / f).read_text(encoding="utf-8")
            used |= set(re.findall(r"Problem\(\s*\d+,\s*\"([a-z_]+)\"", src))
            used |= set(re.findall(r"RunError\(\s*\"([a-z_]+)\"", src))
        self.assertEqual(sorted(used - set(codes.CODES)), [])

    def test_author_path_without_dsn(self):
        """R22: путь автора — без `--source`, DSN и `report run`; в `AGENTS.md` — цикл `draft` и `params`."""
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        for needle in ("report init", "report sources", "report tables", "--table", "report draft", "report open",
                       "report publish", ".report/drafts"):
            self.assertIn(needle, skill)
        for bad in ("--source", "report run", "dsn", "DSN", "postgresql://"):
            self.assertNotIn(bad, skill)
        agents = (KIT / "AGENTS.md").read_text(encoding="utf-8")
        for bad in ("--source", "report run", "postgresql://"):
            self.assertNotIn(bad, agents)
        for needle in ("report draft", "params"):
            self.assertIn(needle, agents)
        self.assertIn("AGENTS.md", (KIT / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_sizes_and_references(self):
        """R26, R27: AGENTS.md ≤ 150 строк, SKILL.md ≤ 300; справки по шагам на месте."""
        self.assertLessEqual(len((KIT / "AGENTS.md").read_text(encoding="utf-8").splitlines()), 150)
        self.assertLessEqual(len((SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()), 300)
        for ref in ("cli", "data", "semantics", "method", "design", "code", "errors"):
            self.assertTrue((SKILL / "references" / f"{ref}.md").is_file(), ref)


class Examples(unittest.TestCase):
    def test_examples_valid_and_neutral(self):
        """R30: 2–3 образца, каждый проходит `validate`, есть README и data.sql с политикой строк; без частностей хоста."""
        ex = sorted(p for p in (KIT / "examples").iterdir() if p.is_dir())
        self.assertTrue(2 <= len(ex) <= 3, ex)
        for e in ex:
            with self.subTest(example=e.name):
                res = validate(e)
                self.assertTrue(res["ok"], res["errors"])
                readme = (e / "README.md").read_text(encoding="utf-8")
                self.assertGreaterEqual(len(readme.splitlines()), 3)
                for bad in ("ауреви", "aurevia", "neral demo"):
                    self.assertNotIn(bad, readme.lower())
                sql = (e / "data.sql").read_text(encoding="utf-8")
                self.assertRegex(sql, r"CREATE SCHEMA")
                self.assertIn("ROW LEVEL SECURITY", sql)
                self.assertIn("reports.scope", sql)


class Delivery(unittest.TestCase):
    def test_wheel_and_skill_deterministic(self):
        """R4: колесо и архив скилла — одинаковые байты при повторной сборке; в колесе нет кода сервиса."""
        import zipfile

        from neral_reports_service import delivery
        w1 = delivery.wheel()
        delivery.wheel.cache_clear()
        delivery.skill_tar.cache_clear()
        self.assertEqual(w1, delivery.wheel())
        s1 = delivery.skill_tar()
        delivery.skill_tar.cache_clear()
        self.assertEqual(s1, delivery.skill_tar())
        names = zipfile.ZipFile(io.BytesIO(w1)).namelist()
        self.assertFalse([n for n in names if n.startswith(("neral_reports_service/", "migrations/"))])
        self.assertIn("neral_reports/kit/AGENTS.md", names)
        self.assertLessEqual(len(w1), 2 * 1024 * 1024)


class Credentials(unittest.TestCase):
    def test_settings_dir_per_platform(self):
        """R8: каталог настроек — по раскладке ОС, одна функция."""
        with mock.patch.object(workspace.sys, "platform", "linux"):
            self.assertTrue(str(workspace.settings_dir()).endswith(os.path.join(".config", "neral-reports")))
        with mock.patch.object(workspace.sys, "platform", "darwin"):
            self.assertIn("Application Support", str(workspace.settings_dir()))
        with mock.patch.object(workspace.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"APPDATA": "C:\\Users\\a\\AppData\\Roaming"}):
            self.assertTrue(str(workspace.settings_dir()).endswith("neral-reports"))

    def test_credentials_file_mode_and_token_priority(self):
        """R8: файл ключей — 0600; `REPORT_TOKEN` сильнее файла; пустой набор удаляет файл."""
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}, clear=False):
            os.environ.pop("REPORT_TOKEN", None)
            with mock.patch.object(workspace.sys, "platform", "linux"):
                workspace.write_credentials({"http://x|i1": {"key": "ak-file"}})
                f = workspace.credentials_file()
                self.assertEqual(f.stat().st_mode & 0o777, 0o600)
                self.assertEqual(workspace.token_for("http://x/", "i1"), "ak-file")
                with mock.patch.dict(os.environ, {"REPORT_TOKEN": "ak-env"}):
                    self.assertEqual(workspace.token_for("http://x", "i1"), "ak-env")
                with self.assertRaises(workspace.Fail):
                    workspace.token_for("http://x", "other")
                workspace.write_credentials({})
                self.assertFalse(f.exists())


class DraftFiles(unittest.TestCase):
    def test_package_files_skip_kit_and_hidden(self):
        """R10: в черновик уходят только файлы пакета — без комплекта, `.report/`, скрытых и `__pycache__`."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in ("report.yaml", "dataset.yaml", "charts/a.vl.json", "AGENTS.md", "CLAUDE.md",
                        "examples/x/report.yaml", ".report/last.json", ".claude/skills/s/SKILL.md",
                        "__pycache__/t.pyc", "tools.py"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("x")
            self.assertEqual(sorted(workspace.package_files(root)),
                             ["charts/a.vl.json", "dataset.yaml", "report.yaml", "tools.py"])

    def test_draft_exit_code(self):
        """R13: 0 — только готовый черновик с чистым `lint`."""
        self.assertEqual(workspace.draft_exit({"status": "ready", "lint": {"ok": True, "issues": []}}), 0)
        self.assertEqual(workspace.draft_exit({"status": "ready", "lint": {"ok": False, "issues": [{"rule": "x"}]}}), 1)
        self.assertEqual(workspace.draft_exit({"status": "ready", "lint": {"ok": False, "error": {"code": "x"}}}), 1)
        self.assertEqual(workspace.draft_exit({"status": "failed", "lint": None}), 1)


if __name__ == "__main__":
    unittest.main()
