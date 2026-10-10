"""T11 (A11): рецепт проекта — задача `demo` (своего `Makefile` нет) проходит стенд по рецепту `recipes/demo.sh`.

Вместо тестов задачи — красный пробник: код `1` доказывает, что стенд дошёл до тестов после сборки по рецепту.
"""

import pytest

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
    assert any(n == "check" and e == "skip" for _, n, e, _ in steps), "шаг check не помечен skip (у demo нет check)"
