"""T11 (A15, R17), T13 (A17, A18; R19, R20): регрессия `run` по затронутым проектам; обрыв связи с ВМ.

Ветки проектов — в клонах во временном каталоге теста. Состав регрессии виден до тестов: заголовок прогона
(`… регрессия <проекты>, …`) и строка пропуска; после создания ВМ прогон прерывается — полная регрессия не нужна.
Скорость полного прогона — замер М2 на рабочей задаче, не здесь.
"""

import os
import re
import signal
import subprocess
import time

import pytest

from lib.sh import step
from ss_kit import (TESTS_BRANCH, Stand, clone, commit, guarded, junit_cases, probe, probe_repo, stand_log,
                    step_times)
from st_kit import e2e_repo, repos_env

pytestmark = pytest.mark.cloud


def test_T11_regression_touched_projects_only(stand, a2, tmp_path):
    task = "stand-speed-reg"
    # код меняется в reports — у него есть каталог регрессии (`tests/reports`); у gw — только документы задачи
    reports = clone(repos_env()["REPORTS_REPO"], tmp_path / "reports", "ss-code")
    commit(reports, "stand-speed-probe.txt", "код reports")
    gw = clone(os.environ.get("GW_REPO", e2e_repo().parent / "gw"), tmp_path / "gw", "ss-tasks")
    commit(gw, "tasks/stand-speed-probe/README.md", "только документы задачи")
    # код меняется и в demo; регрессия — из `main` neral-e2e: нет там `tests/demo` — явный пропуск, не отказ
    demo = clone(repos_env()["DEMO_REPO"], tmp_path / "demo", "ss-code")
    commit(demo, "stand-speed-probe.txt", "код demo")
    demo_suite = subprocess.run(["git", "-C", str(e2e_repo()), "ls-tree", "-d", "main", "tests/demo"],
                                capture_output=True, text=True).stdout.strip()
    st = Stand(stand, task, env={"REPORTS_REPO": str(reports), "GW_REPO": str(gw), "DEMO_REPO": str(demo)})
    out = tmp_path / "out"
    with guarded(a2) as g:
        g.own(task)
        r = st.start("run", out, "--repo", "reports=ss-code", "--repo", "gw=ss-tasks", "--repo", "demo=ss-code", "--tests", TESTS_BRANCH,
                     "--no-check", *probe("probe_ok.py"))
        r.wait_for(lambda: step_times(out).get("vm", {}).get("code") == "0", timeout=1200, what="vm end 0")
        r.signal(signal.SIGINT)
        r.wait(timeout=600)
    log = stand_log(out)
    head = re.search(r"регрессия ([^,]+),", log)
    assert head, "в stand.log нет заголовка прогона с составом регрессии"
    want = ["reports", "demo"] if demo_suite else ["reports"]
    assert head.group(1).split() == want, f"регрессия: {head.group(1)!r}, ожидалось {want} (код изменён в них)"
    assert "regression skip gw: код = main" in log, "в stand.log нет пропуска регрессии gw"
    if not demo_suite:
        assert "regression skip demo: нет tests/demo в main neral-e2e" in log, \
            "в stand.log нет пропуска регрессии demo без каталога тестов"


def test_T13_connection_loss_retry_and_collect(stand, a2, tmp_path):
    """A17 (R19), A18 (R20): обрыв ssh на подготовке — шаг повторён; связь потеряна во время тестов — ВМ остаётся,
    `collect` привозит итоги и удаляет её. Обрыв — SIGTERM процессам `ssh` стенда (сам стенд жив): `ssh` выходит
    кодом `255`, как при сетевом обрыве; SIGKILL дал бы `137` от `timeout`, а R19 повторяет шаг только при `255`."""
    task = "stand-speed-link"
    repo = probe_repo(tmp_path / "probe", "ss-probe")
    st = Stand(stand, task, env={"PROBE_REPO": str(repo)})
    out, out2 = tmp_path / "out", tmp_path / "collect"
    with guarded(a2) as g:
        g.own(task)
        r = st.start("run", out, "--repo", "probe=ss-probe", "--tests", TESTS_BRANCH, "--no-check",
                     "--regression", "", "--reconnects", "0", *probe("probe_minute.py"))
        r.wait_for(lambda: "start" in step_times(out).get("prepare", {}), timeout=1200, what="prepare start")
        time.sleep(20)
        _drop_ssh(r, "prepare")
        r.wait_for(lambda: "start" in step_times(out).get("task", {}), timeout=1800, what="task start")
        time.sleep(10)
        _drop_ssh(r, "task")
        code = r.wait(timeout=600)
        st.texts.append(r.text)
        assert re.search(r"^== \S+ retry prepare 1$", stand_log(out), flags=re.M), \
            "в stand.log нет retry prepare 1 после обрыва ssh на подготовке"
        assert step_times(out).get("prepare", {}).get("code") == "0", "prepare после повтора не завершился кодом 0"
        assert code == 2, f"run после потери связи во время тестов: код {code}, ожидался 2"
        assert "stand.sh collect" in r.text, "run не советует stand.sh collect"
        assert g.own_vms(), "run удалил ВМ после потери связи — итоги потеряны"

        code, _, _ = st.call("collect", out2, timeout=900)
        assert code == 0, f"collect: код {code}, ожидался 0 (пробник зелёный)"
        cases = junit_cases(out2 / "task.xml")
        assert [x["outcome"] for x in cases] == ["passed"], f"итоги collect, task.xml: {cases}"
        assert not g.own_vms(), "collect не удалил ВМ run"


def _drop_ssh(r, where: str):
    r.wait_for(lambda: bool(r.ssh_pids()), timeout=120, what=f"процесс ssh стенда ({where})")
    # только установленные сеансы — ssh, живущий ≥ 3 с: получивший SIGTERM до соединения выходит 143, а не 255
    pids: list[int] = []

    def settled() -> bool:
        first = set(r.ssh_pids())
        time.sleep(3)
        pids[:] = sorted(first & set(r.ssh_pids()))
        return bool(pids)
    r.wait_for(settled, timeout=120, what=f"сеанс ssh стенда старше 3 с ({where})")
    step("обрыв ssh на %s: SIGTERM процессам ssh стенда (%d шт.)", where, len(pids))
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
