"""Приёмка блока 2 B1 (issue #8): живой ClickHouse на временной ВМ A2 — полный прогон `stand.sh run`.

Задача `b1-live-red`: своего набора pytest у lab ещё нет, поэтому набор task — красный пробник из
ветки тестов задачи (код прогона `1`), а живая проверка идёт как проверки проекта по рецепту
`recipes/lab.sh` (`check`): venv с clickhouse-driver, контейнер clickhouse-server на ВМ, генерация
seed 1 (дважды) и seed 2, замены seed1→seed2→seed2→seed1 одной базой lab/gen/loader.py, отпечатки
содержимого после каждой замены, метрики по SQL против metrics.py. Пробник и живой прогон идут
одновременно (наборы стенда параллельны).

Команда стенда создаёт ВМ и удаляет её при любом исходе (фикстура clean_cloud это сверяет);
код 0 — зелёный прогон, код 1 — красные тесты/проверки, код 2 — ошибка стенда (тест не судим).
Данные окружения (адрес ВМ, id облака) в вывод и итоги не попадают — их маску делает стенд.
"""

import pytest

from st_kit import StandRun, repos_env, stand_log_steps

pytestmark = pytest.mark.cloud

TASK = "b1-live-red"
BRANCH = "feature/b1-case"


def test_T_b1_live_clickhouse(stand, clean_cloud, tmp_path):
    task = clean_cloud.own(TASK)
    r = StandRun(stand, [
        "run", "--task", task, "--repo", f"lab={BRANCH}", "--tests", BRANCH,
        "--task-tests", "tests/lab/b1_case/probes/probe_red.py",
        "--regression", "", "--out", str(tmp_path),
    ], tmp_path, env=repos_env())
    code = r.wait(timeout=3600)
    steps = stand_log_steps(tmp_path)
    ends = {n: c for _, n, e, c in steps if e == "end"}
    assert ends.get("vm") == "0" and ends.get("ready") == "0", f"ВМ: {steps}"
    assert ends.get("prepare") == "0", f"prepare: {steps}"
    # prepare рецепта: venv с clickhouse-driver на ВМ
    prepare_log = (tmp_path / "steps" / "prepare.log").read_text(encoding="utf-8", errors="replace")
    assert "clickhouse-driver" in prepare_log, "в prepare.log нет установки clickhouse-driver"

    # образ сторонний — pull по строке в коде lab (remote/images.py)
    pull = [c for _, n, e, c in steps if n == "pull" and e == "end"]
    assert pull and pull[0] in ("", "0"), f"pull: {steps}"
    pull_log = (tmp_path / "steps" / "pull.log").read_text(encoding="utf-8", errors="replace")
    assert "clickhouse/clickhouse-server" in pull_log, "образ clickhouse-server не скачан"

    # своей сборки у lab нет; на свежей ВМ собирается только fakehost ветки тестов
    build = [c for _, n, e, c in steps if n == "build" and e == "end"]
    assert build and build[0] in ("", "0"), f"build: {steps}"

    codes = dict(line.split("=", 1) for line in (tmp_path / "codes").read_text().split() if "=" in line)
    assert codes.get("task") == "1", f"красный пробник: {codes}"

    # живой прогон lab — в check.log (проверки проекта по рецепту)
    assert codes.get("check") == "0", f"живой прогон lab (check): {codes}"
    check = (tmp_path / "check.log").read_text(encoding="utf-8", errors="replace")
    assert "B1 LIVE OK" in check, "в check.log нет итога живого прогона"
    assert check.count("[FAIL]") == 0, "в check.log есть проваленные проверки"
    for fragment in ("replay seed1", "seed1 возврат", "метрики seed 2: roas", "строк 9000"):
        assert fragment in check, f"в check.log нет «{fragment}»"

    assert code == 1, f"код {code}, ожидался 1 (красный пробник)"
