"""Пакет и CLI автора: заготовка, проверка пакета, версия формата, скилл, отсутствие частностей хоста (A1–A3, A15, A17)."""

import os
import re
from pathlib import Path

import pytest

from lib import reports_cli as rc
from report_engine_kit import Runner
from report_engine_pkgs import sales_package

pytestmark = pytest.mark.local


@pytest.fixture
def bare(tmp_path) -> Runner:
    """Без базы и модели: `new` и `validate` к ним не обращаются."""
    return Runner(tmp_path, None, None)


def test_T1_new_package_validates(bare):
    """A1: `report new` → `report validate --json` — успех без ошибок."""
    r = bare.cli("new", "fresh_report", "--dir", str(bare.tmp), "--json")
    assert r.code == 0, r.describe()
    pkg = bare.tmp / "fresh_report"
    for name in ("report.yaml", "dataset.yaml", "methodology.md"):
        assert (pkg / name).is_file(), f"нет обязательного {name} в {pkg}"
    v = bare.cli("validate", str(pkg), "--json")
    assert v.code == 0, v.describe()
    assert v.json["ok"] is True and v.json["errors"] == [], v.describe()


def test_T1b_synthetic_package_validates(bare):
    """A1 (обратная сторона A2): эталонный синтетический пакет теста корректен — иначе отрицательные тесты пусты."""
    pkg = bare.package()
    v = bare.cli("validate", str(pkg), "--json")
    assert v.code == 0 and v.json["ok"] is True, v.describe()


def _broken_package():
    """По одной ошибке в каждой части; у каждой — свой узнаваемый идентификатор."""
    p = sales_package().copy()
    rep = p.files["report.yaml"]
    cl, tpl = rep["claims"], rep["layout"]
    rep["steps"] = ["prepare", "agent", "write", "render", "check", "fly_step"]           # схема
    rep["prepare"].append({"as": "ghost", "tool": "compare",
                           "args": {"query": "no_such_query", "args": {}, "period_col": "period",
                                    "value_col": "amount", "current": "${params.no_such_param}",
                                    "previous": "${params.previous}"}})               # запрос и параметр
    rep["tools"].append("no_such_tool")                                                 # тул
    rep["model"]["provider"]["require_parameters"] = False                              # provider
    p.files["queries.sql"] += "\n-- name: leaky_query\nSELECT period, amount FROM data.sales;\n"  # без scope_*
    cl["kinds"]["weird_kind"] = {"causal": False, "predicates": [{"magic_predicate": {"fact": 0}}]}
    cl["rules"]["empty_rule"] = {"predicates": []}
    cl["fields"]["huge_field"] = {"values": [f"v{i}" for i in range(1001)]}    # предел strict: число значений enum
    cl["fields"]["wide_field"] = {"values": [f"w{i:03d}-" + "я" * 55 for i in range(300)]}  # > 250 и > 15 000 символов
    tpl["sections"][0]["blocks"].append({"type": "kpi", "ref": "phantom_alias.delta"})  # ссылка шаблона
    p.files["tools.py"] += '''

@tool
def odd_tool(q: Query, value: complex) -> Facts:
    """Неподдерживаемый тип аргумента.

    Args:
        value: комплексное число.
    """
    return Facts()
'''
    expected = {  # идентификатор → файл, где должна быть ошибка
        "fly_step": "report.yaml", "no_such_query": "report.yaml", "no_such_param": "report.yaml",
        "no_such_tool": "report.yaml", "require_parameters": "report.yaml", "leaky_query": "queries.sql",
        "magic_predicate": "report.yaml", "empty_rule": "report.yaml", "huge_field": "report.yaml", "wide_field": "report.yaml",
        "phantom_alias": "report.yaml", "odd_tool": "tools.py",
    }
    return p, expected


def test_T2_validate_reports_all_errors(bare):
    """A2: все ошибки за один проход, у каждой — файл, путь, код, сообщение, подсказка."""
    p, expected = _broken_package()
    pkg = bare.package(p)
    v = bare.cli("validate", str(pkg), "--json")
    assert v.code == 1, v.describe()
    errors = v.json["errors"]
    assert v.json["ok"] is False and errors, v.describe()
    for e in errors:
        for k in ("file", "path", "code", "message", "hint"):
            assert k in e, f"у ошибки нет поля {k}: {e}"
        assert e["file"] and e["code"] and e["message"], f"пустые поля ошибки: {e}"
    missing = []
    for ident, file in expected.items():
        hit = [e for e in errors if Path(e["file"]).name == file
               and ident in f"{e['path']} {e['message']}"]
        if not hit:
            missing.append(f"{ident} в {file}")
    assert not missing, f"validate не нашёл: {missing}\nвсе ошибки: {errors}"


def test_T3_unsupported_format_version(bare):
    """A3: пакет другой мажорной версии формата отклоняется кодом `unsupported_format`."""
    p = sales_package().copy()
    p.files["report.yaml"]["format_version"] = "2.0"
    v = bare.cli("validate", str(bare.package(p)), "--json")
    assert v.code == 1, v.describe()
    assert v.json["code"] == "unsupported_format" or any(e["code"] == "unsupported_format" for e in v.json["errors"]), \
        v.describe()


def _repo() -> Path:
    v = os.environ.get("REPORTS_REPO")
    if not v:
        pytest.fail("не задано REPORTS_REPO: путь к рабочему дереву neral-reports", pytrace=False)
    return Path(v).resolve()


def test_T15_skill_format(bare):
    """A15: скилл `create-ai-report` в формате Agent Skills; команды и файлы, на которые он ссылается, существуют."""
    root = _repo() / "skills" / "create-ai-report"
    md = root / "SKILL.md"
    assert md.is_file(), f"нет {md}"
    text = md.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "нет frontmatter YAML между строками ---"
    front = dict(re.findall(r"^(name|description):\s*(.+)$", m.group(1), re.M))
    assert front.get("name", "").strip().strip("'\"") == "create-ai-report", f"name ≠ имени каталога: {front}"
    desc = front.get("description", "").strip().strip("'\"")
    assert 0 < len(desc) <= 1024, f"description пуст или длиннее 1024: {len(desc)}"
    assert len(text.splitlines()) < 500, "SKILL.md длиннее 500 строк — справку вынести в references/"
    for cmd in sorted(set(re.findall(r"\breport (new|validate|run|replay)\b", text))):
        h = bare.cli(cmd, "--help")
        assert h.code == 0, f"скилл ссылается на `report {cmd}`, а `--help` не работает:\n{h.describe()}"
    for ref in re.findall(r"\]\(((?!https?:)[^)#]+)\)", text):
        assert (root / ref).exists(), f"скилл ссылается на отсутствующий файл {ref}"


def _host_words() -> list[str]:
    """Словарь частностей хостов — из окружения, не из теста: имена сценариев хоста и явный список."""
    words = [w.strip() for w in os.environ.get("E2E_HOST_WORDS", "").split(",") if w.strip()]
    demo = os.environ.get("DEMO_REPO")
    if demo and (Path(demo) / "scenarios").is_dir():
        words += [d.name for d in (Path(demo) / "scenarios").iterdir() if d.is_dir() and not d.name.startswith("_")]
    if not words:
        pytest.fail("задайте DEMO_REPO (имена сценариев хоста) и/или E2E_HOST_WORDS — словарь частностей хостов",
                    pytrace=False)
    return words


def test_T17_module_knows_no_host():
    """A17: в коде модуля и скилле нет имён хостов, их схем и датасетов."""
    repo = _repo()
    words = _host_words()
    pattern = re.compile("|".join(re.escape(w) for w in words), re.I)
    roots = [repo / "neral_reports", repo / "skills"]
    assert (repo / "neral_reports").is_dir(), f"нет кода модуля {repo / 'neral_reports'}"
    hits = []
    for root in roots:
        for f in root.rglob("*"):
            if f.is_file() and f.suffix in {".py", ".md", ".json", ".yaml", ".yml", ".sql", ".txt", ".toml"}:
                for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if pattern.search(line):
                        hits.append(f"{f.relative_to(repo)}:{n}: {line.strip()[:120]}")
    assert not hits, "частности хоста в модуле:\n" + "\n".join(hits[:50])


def test_T17b_cli_help_lists_commands(bare):
    """R6 (к A1): у CLI есть команды new / validate / run / replay со справкой."""
    for cmd in ("new", "validate", "run", "replay"):
        h = rc.run([cmd, "--help"], bare.env(), bare.tmp)
        assert h.code == 0, h.describe()
