"""T12, T13 (A6, A7): срок жизни ВМ по простою — сессия без команд и брошенный `run`, простой 5 мин."""

import signal
import time

import pytest

from lib.sh import step
from ss_kit import TESTS_BRANCH, Stand, guarded, session_vms, step_times

pytestmark = pytest.mark.cloud


def _wait_until(t: float):
    time.sleep(max(0.0, t - time.monotonic()))


def test_T12_idle_session_powers_off_and_reaped(stand, a2, tmp_path):
    """A6 (R7, R8): `up --idle 5m` и ни одной команды — через ≤ 5 + 5 мин ВМ выключена; `reap` удаляет её."""
    task = "stand-speed-idle"
    st = Stand(stand, task)
    with guarded(a2) as g:
        g.own(task)
        try:
            code, _, _ = st.call("up", tmp_path / "up", "--repo", "reports=main", "--tests", TESTS_BRANCH,
                                 "--idle", "5m", timeout=3600)
            t_last = time.monotonic()                  # последняя команда сессии — конец up
            assert code == 0, f"up: код {code}"
            name = str(session_vms(a2, task)[0]["name"])
            step("ждём простой 5 мин + 5 мин: ВМ должна выключиться своим таймером")
            _wait_until(t_last + 10 * 60)
            states = [s.get("power_state") for s in session_vms(a2, task)]
            assert states and all(x != "on" for x in states), f"через 10 мин без команд ВМ не выключена: {states}"
            st.plain("reap")
            assert not session_vms(a2, task), "reap не удалил ВМ сессии, простоявшую дольше idle"
            assert name not in st.plain("status", timeout=120).text, "status показывает удалённую сессию"
        finally:
            if session_vms(a2, task):
                st.call("down", None, timeout=900)


def test_T13_abandoned_run_reaped_by_idle(stand, a2, clean_cloud, tmp_path):
    """A7 (R9): `run --idle 5m` убит `kill -9` после `ready` — через 1 мин `reap` его не трогает, через 7 мин удаляет."""
    task = clean_cloud.own("stand-speed-kill")
    st = Stand(stand, task)
    r = st.start("run", tmp_path, "--repo", "reports=main", "--tests", TESTS_BRANCH, "--regression", "",
                 "--no-check", "--idle", "5m", "--task-tests", "tests/platform/e2e-stand-a2/probes/probe_slow.py")
    r.wait_for(lambda: step_times(tmp_path).get("ready", {}).get("code") == "0", timeout=1800, what="ready end 0")
    r.signal(signal.SIGKILL)
    r.wait(timeout=60)
    t_kill = time.monotonic()
    assert clean_cloud.own_vms(), "ВМ исчезла сразу после kill -9 — тест не проверяет уборщик"
    _wait_until(t_kill + 60)
    st.plain("reap")
    assert clean_cloud.own_vms(), "reap через 1 мин после kill -9 удалил ВМ — раньше простоя 5 мин"
    step("ждём простой 5 мин от последнего пульса + 2 мин")
    _wait_until(t_kill + 7 * 60)
    st.plain("reap")
    assert not clean_cloud.own_vms(), "reap через 7 мин после kill -9 не удалил ВМ брошенного run (срок — 3 ч)"
