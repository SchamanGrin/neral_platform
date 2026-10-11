"""T5–T9, T12, T13 (A4–A6, A8, A10, A12, A13): отказы — красные тесты, прерывание, `kill -9`, таймаут готовности,
нет ключа, два прогона одновременно, обрыв ssh.

Вместо тестов задачи стенд гоняет пробники `probes/` из ветки тестов этой задачи, без регрессии и `make check`.
Каждый прогон — со своим именем задачи: тест судит только свои ВМ (`clean_cloud.own`).
"""

import os
import signal
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from lib.a2api import inventory_path, read_env_file
from lib.sh import run, step
from st_kit import StandRun, probe_args, repos_env, stand_log_steps, vm_prefix

pytestmark = pytest.mark.cloud


def _task_started(out: Path):
    return lambda: (out / "stand.log").exists() and any(
        n == "task" and e == "start" for _, n, e, _ in stand_log_steps(out))


def _step_names(out: Path) -> list[str]:
    """Имена шагов `stand.log`, включая строки без start/end (`== <время> reconnect <n>`)."""
    return [ln.split()[2] for ln in (out / "stand.log").read_text(encoding="utf-8").splitlines()
            if ln.startswith("== ") and len(ln.split()) >= 3]


def _failures(xml: Path) -> int:
    root = ET.parse(xml).getroot()
    return sum(int(s.get("failures", 0)) for s in ([root] if root.tag == "testsuite" else root.iter("testsuite")))


def test_T5_red_test_exit1_vm_deleted(stand, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-red")
    r = StandRun(stand, probe_args(task, "probe_red.py", tmp_path), tmp_path, env=repos_env())
    code = r.wait(timeout=3600)
    assert code == 1, f"код {code}, ожидался 1 (красный тест)"
    assert (tmp_path / "task.log").exists(), "task.log не привезён"
    failures = _failures(tmp_path / "task.xml")
    assert failures == 1, f"в task.xml failures={failures}, ожидался 1"


def test_T6_sigint_deletes_vm(stand, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-int")
    r = StandRun(stand, probe_args(task, "probe_slow.py", tmp_path), tmp_path, env=repos_env())
    r.wait_for(_task_started(tmp_path), timeout=3600, what="старт тестов задачи (task start в stand.log)")
    time.sleep(30)
    r.signal(signal.SIGINT)
    code = r.wait(timeout=300)
    assert code != 0, "после SIGINT код 0"
    names = [n for _, n, _, _ in stand_log_steps(tmp_path)]
    assert "delete" in names, "в stand.log нет шага delete после прерывания"


def _ready(out: Path):
    return lambda: (out / "stand.log").exists() and any(
        n == "ready" and e == "end" and c in ("", "0") for _, n, e, c in stand_log_steps(out))


def test_T7_kill9_then_reap(stand, a2, clean_cloud, tmp_path):
    ttl = 15 * 60
    task = clean_cloud.own("e2e-stand-a2-kill")
    r = StandRun(stand, probe_args(task, "probe_slow.py", tmp_path, "--ttl", "15m"), tmp_path, env=repos_env())
    r.wait_for(lambda: bool(clean_cloud.own_vms()), timeout=600, what="ВМ прогона в тестовом проекте")
    t_vm = time.monotonic()                            # создание ВМ — не позже первого её появления в опросе
    r.wait_for(_ready(tmp_path), timeout=ttl - 120, what="ready end 0 (таймер выключения назначен)")
    r.signal(signal.SIGKILL)
    r.wait(timeout=60)
    assert clean_cloud.own_vms(), "ВМ исчезла сразу после kill -9 — некому было её удалять, тест не проверяет уборщик"
    step("ждём срок жизни ВМ (%d с) + 2 мин: ВМ должна выключиться своим таймером", ttl)
    time.sleep(max(0, ttl + 120 - (time.monotonic() - t_vm)))
    states = [s.get("power_state") for s in clean_cloud.own_vms()]
    assert states and all(st != "on" for st in states), f"к концу срока ВМ не выключена таймером: power_state {states}"
    run(["bash", stand, "reap"], timeout=900, stream=True)
    st = run(["bash", stand, "status"], timeout=120)
    assert not clean_cloud.own_vms(), f"после reap ВМ осталась; status:\n{st.text[-2000:]}"


def test_T8_ready_timeout_exit2(stand, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-timeout")
    r = StandRun(stand, probe_args(task, "probe_red.py", tmp_path, "--ready-timeout", "1"), tmp_path, env=repos_env())
    code = r.wait(timeout=1800)
    assert code == 2, f"код {code}, ожидался 2 (таймаут готовности)"
    steps = stand_log_steps(tmp_path)
    ready_end = [c for _, n, e, c in steps if n == "ready" and e == "end"]
    assert ready_end and ready_end[0] not in ("", "0"), f"шаг ready не завершился ошибкой: {ready_end}"
    assert any(n == "delete" for _, n, _, _ in steps), "в stand.log нет шага delete"


def test_T9_no_api_key_exit2(stand, a2, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-nokey")
    inv = read_env_file(inventory_path())
    inv["A2_API_KEY_VAR"] = "E2E_STAND_NO_SUCH_KEY"
    bad = tmp_path / "inventory.env"
    bad.write_text("".join(f"{k}={v}\n" for k, v in inv.items()), encoding="utf-8")
    r = run(["bash", stand, *probe_args(task, "probe_red.py", tmp_path / "out")],
            env={**repos_env(), "A2_TEST_INVENTORY": str(bad)}, timeout=300, check=False)
    assert r.code == 2, f"код {r.code}, ожидался 2\n{r.describe()}"
    assert "E2E_STAND_NO_SUCH_KEY" in r.text, "вывод не называет переменную ключа"
    assert not any(str(s.get("name", "")).startswith(vm_prefix(task)) for s in clean_cloud.watch.seen.values()) \
        and not clean_cloud.own_vms(), "ВМ создана без ключа API"


def test_T12_two_runs_at_once(stand, clean_cloud, tmp_path):
    runs = []
    for kind in ("a", "b"):
        task = clean_cloud.own(f"e2e-stand-a2-par-{kind}")
        out = tmp_path / kind
        runs.append(StandRun(stand, probe_args(task, "probe_red.py", out), out, env=repos_env()))
    codes = [r.wait(timeout=3600) for r in runs]
    assert codes == [1, 1], f"коды прогонов {codes}, ожидались [1, 1] (у каждого — свой красный пробник)"
    names = {str(s.get("name")) for s in clean_cloud.watch.seen.values() if clean_cloud.mine(s)}
    assert len(names) == 2, f"ВМ прогонов в облаке: {sorted(names)}, ожидались две с разными именами"
    assert clean_cloud.own_together() >= 2, "ВМ двух прогонов не были в облаке одновременно — прогоны шли не параллельно"
    for r in runs:
        assert _failures(r.out / "task.xml") == 1, f"{r.out}: в task.xml не один упавший тест"


def test_T13_ssh_drop_reconnects(stand, clean_cloud, tmp_path):
    task = clean_cloud.own("e2e-stand-a2-ssh")
    r = StandRun(stand, probe_args(task, "probe_slow.py", tmp_path), tmp_path, env=repos_env())
    r.wait_for(_task_started(tmp_path), timeout=3600, what="старт тестов задачи (task start в stand.log)")
    time.sleep(60)
    r.wait_for(lambda: bool(r.ssh_pids()), timeout=120, what="процесс ssh стенда во время тестов")
    pids = r.ssh_pids()
    step("обрыв ssh: SIGKILL процессам ssh стенда (%d шт.), сам стенд жив", len(pids))
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    code = r.wait(timeout=3600)
    assert any(n == "reconnect" for n in _step_names(tmp_path)), "в stand.log нет строки reconnect после обрыва ssh"
    assert code == 0, f"код {code} после обрыва ssh, ожидался 0 (стенд переподключается, пробник зелёный)"
    root = ET.parse(tmp_path / "task.xml").getroot()
    passed = sum(int(s.get("tests", 0)) - int(s.get("failures", 0)) - int(s.get("errors", 0))
                 for s in ([root] if root.tag == "testsuite" else root.iter("testsuite")))
    assert passed == 1, f"в task.xml passed={passed}, ожидался 1"
