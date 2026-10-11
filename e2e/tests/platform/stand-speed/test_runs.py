"""T15–T17 (A12, A15, A16): полный прогон `run` — параллельный pytest на `m1.medium` и регрессия по затронутым
проектам.

T15 — четыре полных прогона `reports` (≈1,5 ч): последовательный (`--workers 0`) — эталон итогов, затем три с
`--workers 4`. Ветка тестов — `E2E_FULL_TESTS`, по умолчанию текущая ветка `E2E_REPO` (на этапе 5 — рабочее дерево
`feature/stand-speed` с обвязкой R13). T16, T17 — ветки проектов в клонах во временном каталоге теста.
"""

import os
import re
import signal
import subprocess

import pytest

from lib.sh import step
from ss_kit import TESTS_BRANCH, Stand, clone, codes, commit, guarded, junit_cases, probe, stand_log, step_times
from st_kit import e2e_repo, repos_env

pytestmark = pytest.mark.cloud

FULL = ["--repo", "reports=main", "--task-tests", "tests/reports/service-contract", "--regression", "reports"]


def _full_tests_branch() -> str:
    b = os.environ.get("E2E_FULL_TESTS")
    if b:
        return b
    r = subprocess.run(["git", "-C", str(e2e_repo()), "branch", "--show-current"], capture_output=True, text=True)
    return r.stdout.strip() or "main"


def _outcomes(out) -> dict:
    res = {}
    for f in ("task.xml", "regression.xml"):
        for x in junit_cases(out / f):
            res[(f, *x["id"])] = x["outcome"]
    return res


def _vm(out) -> dict:
    return dict(ln.split("=", 1) for ln in (out / "vm").read_text().splitlines() if "=" in ln and not ln.startswith(" "))


def test_T15_full_reports_parallel(stand, a2, tmp_path):
    """A12 (R11, R13, R15): три полных прогона `--workers 4` — каждый ≤ 15 мин, итоги = последовательному, пик ≤ 7 ГБ."""
    task = "stand-speed-full"
    st = Stand(stand, task)
    tests = _full_tests_branch()
    with guarded(a2) as g:
        g.own(task)
        step("эталон: последовательный прогон (--workers 0), ветка тестов %s", tests)
        seq = tmp_path / "seq"
        code0, _, secs0 = st.call("run", seq, *FULL, "--tests", tests, "--workers", "0", timeout=3 * 3600)
        assert code0 in (0, 1), f"эталонный прогон: код {code0} (ошибка стенда), итоги — {seq}"
        ref = _outcomes(seq)
        assert ref, "в эталонном прогоне нет тестов"
        step("эталон: код %d, %d тестов, %.0f с", code0, len(ref), secs0)
        for i in (1, 2, 3):
            out = tmp_path / f"par-{i}"
            code, _, secs = st.call("run", out, *FULL, "--tests", tests, "--workers", "4", timeout=3 * 3600)
            assert code == code0, f"прогон {i}: код {code}, у последовательного {code0}; итоги — {out}"
            got = _outcomes(out)
            diff = sorted(k for k in ref.keys() | got.keys() if ref.get(k) != got.get(k))
            assert not diff, f"прогон {i}: итоги расходятся с последовательным ({len(diff)}): " + \
                "; ".join(f"{k}: {ref.get(k)} → {got.get(k)}" for k in diff[:15])
            vm = _vm(out)
            assert vm.get("flavor") == "m1.medium" and vm.get("cpus") == "4", f"прогон {i}: тариф по умолчанию — {vm}"
            assert int(vm.get("mem_peak_mb", "99999")) <= 7 * 1024, f"прогон {i}: пик памяти {vm.get('mem_peak_mb')} МБ > 7 ГБ"
            assert secs <= 900, f"прогон {i}: {secs:.0f} с от run до кода, цель ≤ 900"


def test_T16_regression_all_touched_projects(stand, a2, tmp_path):
    """A15 (R17): в `run` без `--regression` регрессия — каждый проект из `--repo` с изменённым кодом.

    Состав регрессии читается из заголовка прогона (`… регрессия <проекты> …`, вывод действующего стенда); после
    создания ВМ прогон прерывается — полная регрессия двух проектов здесь не нужна.
    """
    task = "stand-speed-reg"
    reports = clone(repos_env()["REPORTS_REPO"], tmp_path / "reports", "ss-code")
    commit(reports, "neral_reports_service/__init__.py", "# stand-speed: код reports")
    gw = clone(os.environ.get("GW_REPO", e2e_repo().parent / "gw"), tmp_path / "gw", "ss-code")
    commit(gw, "stand-speed-probe.txt", "код gw")
    st = Stand(stand, task, env={"REPORTS_REPO": str(reports), "GW_REPO": str(gw)})
    out = tmp_path / "out"
    with guarded(a2) as g:
        g.own(task)
        r = st.start("run", out, "--repo", "reports=ss-code", "--repo", "gw=ss-code", "--tests", TESTS_BRANCH,
                     "--no-check", *probe("probe_ok.py"))
        r.wait_for(lambda: step_times(out).get("vm", {}).get("code") == "0", timeout=1200, what="vm end 0")
        r.signal(signal.SIGINT)
        r.wait(timeout=600)
    head = re.search(r"регрессия ([^,]+),", stand_log(out))
    assert head, "в stand.log нет заголовка прогона с составом регрессии"
    assert set(head.group(1).split()) == {"reports", "gw"}, f"регрессия: {head.group(1)!r}, ожидались reports и gw"


def test_T17_regression_skipped_without_code(stand, a2, tmp_path):
    """A16 (R17): ветка отличается от `main` только в `tasks/` — регрессия пропущена, код — по пробнику задачи."""
    task = "stand-speed-noreg"
    reports = clone(repos_env()["REPORTS_REPO"], tmp_path / "reports", "ss-tasks")
    commit(reports, "tasks/stand-speed-probe/README.md", "только документы задачи")
    st = Stand(stand, task, env={"REPORTS_REPO": str(reports)})
    out = tmp_path / "out"
    with guarded(a2) as g:
        g.own(task)
        code, _, _ = st.call("run", out, "--repo", "reports=ss-tasks", "--tests", TESTS_BRANCH, "--no-check",
                             *probe("probe_ok.py"), timeout=3 * 3600)
    assert "regression skip reports: код = main" in stand_log(out), "в stand.log нет пропуска регрессии reports"
    assert "regression" not in codes(out), f"codes с регрессией: {codes(out)}"
    assert code == 0, f"код {code}, ожидался 0 (пробник задачи зелёный)"
