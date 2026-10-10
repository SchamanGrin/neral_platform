"""T11 (A11): рецепт проекта — задача `demo` (своего `Makefile` нет) проходит стенд по рецепту `recipes/demo.sh`.

Вместо тестов задачи — красный пробник (код `1`); проверки проекта (`check`: pytest и браузерные тесты `demo` `main`)
идут по рецепту и должны быть зелёными. Пароли одноразового `.env` ВМ не выходят в вывод и итоги.
"""

import pytest

import re

from st_kit import StandRun, probe_args, repos_env, stand_log_steps

pytestmark = pytest.mark.cloud


def test_T11_demo_recipe(stand, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-demo")
    r = StandRun(stand, probe_args(task, "probe_red.py", tmp_path, repo="demo=main", check=True), tmp_path, env=repos_env())
    code = r.wait(timeout=3600)
    assert code == 1, f"код {code}, ожидался 1 (красный пробник после сборки demo)"
    steps = stand_log_steps(tmp_path)
    build = [c for _, n, e, c in steps if n == "build" and e == "end"]
    assert build and build[0] in ("", "0"), f"сборка demo по рецепту: {build}"
    codes = dict(line.split("=", 1) for line in (tmp_path / "codes").read_text().split() if "=" in line)
    assert codes.get("check") == "0", f"проверки demo (pytest, Playwright): {codes}"
    check = (tmp_path / "check.log").read_text(encoding="utf-8", errors="replace")
    assert re.search(r"\d+ passed in ", check), "в check.log нет итога pytest"
    assert re.search(r"\d+ passed \(", check), "в check.log нет итога Playwright — браузерные тесты не шли"
    assert (tmp_path / "check" / "playwright-report" / "index.html").exists(), "отчёт Playwright не привезён"
    texts = [r.text] + [p.read_text(encoding="utf-8", errors="replace") for p in tmp_path.rglob("*")
                        if p.is_file() and p.suffix in ("", ".log", ".xml", ".txt")]
    leaked = [t for t in texts if re.search(r"(WEB_PG|PG|POSTGRES_)PASSWORD\s*[=:]\s*\S", t)]
    assert not leaked, "пароли одноразового .env ВМ — в выводе или итогах"
