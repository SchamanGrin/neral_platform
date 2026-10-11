"""T11 (A15, R17): регрессия `run` — по затронутым проектам, проект без изменений кода пропускается.

Ветки проектов — в клонах во временном каталоге теста. Состав регрессии виден до тестов: заголовок прогона
(`… регрессия <проекты>, …`) и строка пропуска; после создания ВМ прогон прерывается — полная регрессия не нужна.
Скорость полного прогона — замер М2 на рабочей задаче, не здесь.
"""

import os
import re
import signal

import pytest

from ss_kit import TESTS_BRANCH, Stand, clone, commit, guarded, probe, stand_log, step_times
from st_kit import e2e_repo, repos_env

pytestmark = pytest.mark.cloud


def test_T11_regression_touched_projects_only(stand, a2, tmp_path):
    task = "stand-speed-reg"
    reports = clone(repos_env()["REPORTS_REPO"], tmp_path / "reports", "ss-tasks")
    commit(reports, "tasks/stand-speed-probe/README.md", "только документы задачи")
    gw = clone(os.environ.get("GW_REPO", e2e_repo().parent / "gw"), tmp_path / "gw", "ss-code")
    commit(gw, "stand-speed-probe.txt", "код gw")
    st = Stand(stand, task, env={"REPORTS_REPO": str(reports), "GW_REPO": str(gw)})
    out = tmp_path / "out"
    with guarded(a2) as g:
        g.own(task)
        r = st.start("run", out, "--repo", "reports=ss-tasks", "--repo", "gw=ss-code", "--tests", TESTS_BRANCH,
                     "--no-check", *probe("probe_ok.py"))
        r.wait_for(lambda: step_times(out).get("vm", {}).get("code") == "0", timeout=1200, what="vm end 0")
        r.signal(signal.SIGINT)
        r.wait(timeout=600)
    log = stand_log(out)
    head = re.search(r"регрессия ([^,]+),", log)
    assert head, "в stand.log нет заголовка прогона с составом регрессии"
    assert head.group(1).split() == ["gw"], f"регрессия: {head.group(1)!r}, ожидался только gw (код изменён в нём)"
    assert "regression skip reports: код = main" in log, "в stand.log нет пропуска регрессии reports"
