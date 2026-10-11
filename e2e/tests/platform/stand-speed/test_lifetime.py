"""T12–T14 (A6–A8): срок жизни ВМ по простою и уборщик — сессия без команд, брошенный `run`, чужая ВМ проекта.

Каждый тест — своё имя задачи и ожидание по часам облака (15–20 мин): тесты долгие, но дешёвые (одна ВМ).
"""

import os
import signal
import subprocess
import sys
import time

import pytest

from lib.sh import step
from ss_kit import TESTS_BRANCH, Stand, guarded, session_vms, step_times
from st_kit import e2e_repo, repos_env

pytestmark = pytest.mark.cloud


def _wait_until(t: float):
    time.sleep(max(0.0, t - time.monotonic()))


def test_T12_idle_session_powers_off_and_reaped(stand, a2, tmp_path):
    """A6 (R7, R8): `up --idle 15m` и ни одной команды — через ≤ 15 + 5 мин ВМ выключена; `reap` удаляет её."""
    task = "stand-speed-idle"
    st = Stand(stand, task)
    with guarded(a2) as g:
        g.own(task)
        try:
            code, _, _ = st.call("up", tmp_path / "up", "--repo", "reports=main", "--tests", TESTS_BRANCH,
                                 "--idle", "15m", timeout=3600)
            t_last = time.monotonic()                  # последняя команда сессии — конец up
            assert code == 0, f"up: код {code}"
            name = str(session_vms(a2, task)[0]["name"])
            step("ждём простой 15 мин + 5 мин: ВМ должна выключиться своим таймером")
            _wait_until(t_last + 20 * 60)
            states = [s.get("power_state") for s in session_vms(a2, task)]
            assert states and all(x != "on" for x in states), f"через 20 мин простоя ВМ не выключена: {states}"
            st.plain("reap")
            assert not session_vms(a2, task), "reap не удалил ВМ сессии, простоявшую дольше idle"
            assert name not in st.plain("status", timeout=120).text, "status показывает удалённую сессию"
        finally:
            if session_vms(a2, task):
                st.call("down", None, timeout=900)


def test_T13_abandoned_run_reaped_by_idle(stand, a2, clean_cloud, tmp_path):
    """A7 (R9): `run --idle 15m` убит `kill -9` после `ready` — до 15 мин `reap` его не трогает, после — удаляет."""
    task = clean_cloud.own("stand-speed-kill")
    st = Stand(stand, task)
    r = st.start("run", tmp_path, "--repo", "reports=main", "--tests", TESTS_BRANCH, "--regression", "",
                 "--no-check", "--idle", "15m", "--task-tests", "tests/platform/e2e-stand-a2/probes/probe_slow.py")
    r.wait_for(lambda: step_times(tmp_path).get("ready", {}).get("code") == "0", timeout=1800, what="ready end 0")
    r.signal(signal.SIGKILL)
    r.wait(timeout=60)
    t_kill = time.monotonic()
    assert clean_cloud.own_vms(), "ВМ исчезла сразу после kill -9 — тест не проверяет уборщик"
    _wait_until(t_kill + 5 * 60)
    st.plain("reap")
    assert clean_cloud.own_vms(), "reap через 5 мин после kill -9 удалил ВМ — раньше простоя 15 мин"
    step("ждём простой 15 мин от последнего пульса + 2 мин")
    _wait_until(t_kill + 17 * 60)
    st.plain("reap")
    assert not clean_cloud.own_vms(), "reap через 17 мин после kill -9 не удалил ВМ брошенного run (срок — 3 ч)"


def test_T14_reap_keeps_foreign_vm(stand, a2, tmp_path):
    """A8 (R8): ВМ проекта с именем не `e2e-…` старше 10 мин — `reap` её не трогает.

    ВМ создаётся командой стенда `a2.py create` (её контракт — `create <state> <name> <ttl_min> <flavor>`) и
    удаляется `a2.py delete` в конце теста при любом исходе.
    """
    a2py = e2e_repo() / "stand" / "a2" / "a2.py"
    name = f"keep-stand-speed-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    env = {**os.environ, **repos_env()}

    def a2cmd(*args: str, timeout: float = 900) -> int:
        return subprocess.run([sys.executable, "-I", str(a2py), *args], env=env, timeout=timeout,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode

    try:
        assert a2cmd("create", str(state), name, "60", "m1.medium") == 0, "чужая ВМ не создана"
        t0 = time.monotonic()
        mine = lambda: [s for s in a2.servers() if s.get("name") == name]  # noqa: E731
        assert mine(), f"ВМ {name} не видна в проекте"
        step("ждём возраст чужой ВМ > 10 мин")
        _wait_until(t0 + 11 * 60)
        Stand(stand, "stand-speed-foreign").plain("reap")
        assert mine(), f"reap удалил ВМ {name} с именем не e2e-… (не ВМ стенда)"
    finally:
        if (state / "id").exists():
            a2cmd("delete", str(state))
        assert not [s for s in a2.servers() if s.get("name") == name], f"ВМ {name} не удалена — удалить вручную"
