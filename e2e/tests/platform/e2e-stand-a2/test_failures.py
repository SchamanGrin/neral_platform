"""T5–T9 (A4, A5, A6, A8, A10): отказы — красные тесты, прерывание, `kill -9`, таймаут готовности, нет ключа.

Вместо тестов задачи стенд гоняет пробники `probes/` из ветки тестов этой задачи, без регрессии и `make check`.
"""

import signal
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from lib.a2api import inventory_path, read_env_file
from lib.sh import run, step
from st_kit import StandRun, probe_args, repos_env, stand_log_steps

pytestmark = pytest.mark.cloud


def _task_started(out: Path):
    return lambda: (out / "stand.log").exists() and any(
        n == "task" and e == "start" for _, n, e, _ in stand_log_steps(out))


def test_T5_red_test_exit1_vm_deleted(stand, clean_cloud, tmp_path):
    r = StandRun(stand, probe_args("e2e-stand-a2-red", "probe_red.py", tmp_path), tmp_path, env=repos_env())
    code = r.wait(timeout=3600)
    assert code == 1, f"код {code}, ожидался 1 (красный тест)"
    assert (tmp_path / "task.log").exists(), "task.log не привезён"
    root = ET.parse(tmp_path / "task.xml").getroot()
    failures = sum(int(s.get("failures", 0)) for s in ([root] if root.tag == "testsuite" else root.iter("testsuite")))
    assert failures == 1, f"в task.xml failures={failures}, ожидался 1"


def test_T6_sigint_deletes_vm(stand, clean_cloud, tmp_path):
    r = StandRun(stand, probe_args("e2e-stand-a2-int", "probe_slow.py", tmp_path), tmp_path, env=repos_env())
    r.wait_for(_task_started(tmp_path), timeout=3600, what="старт тестов задачи (task start в stand.log)")
    time.sleep(30)
    r.signal(signal.SIGINT)
    code = r.wait(timeout=300)
    assert code != 0, "после SIGINT код 0"
    names = [n for _, n, _, _ in stand_log_steps(tmp_path)]
    assert "delete" in names, "в stand.log нет шага delete после прерывания"


def test_T7_kill9_then_reap(stand, a2, clean_cloud, tmp_path):
    ttl = 180
    r = StandRun(stand, probe_args("e2e-stand-a2-kill", "probe_slow.py", tmp_path, "--ttl", "3m"), tmp_path,
                 env=repos_env())
    r.wait_for(lambda: bool(a2.servers()), timeout=600, what="ВМ в тестовом проекте")
    t_vm = time.monotonic()
    r.signal(signal.SIGKILL)
    r.wait(timeout=60)
    assert a2.servers(), "ВМ исчезла сразу после kill -9 — некому было её удалять, тест не проверяет уборщик"
    step("ждём срок жизни ВМ (%d с) и запускаем reap", ttl)
    time.sleep(max(0, ttl + 30 - (time.monotonic() - t_vm)))
    run(["bash", stand, "reap"], timeout=900, stream=True)
    st = run(["bash", stand, "status"], timeout=120)
    assert not a2.servers(), f"после reap ВМ осталась; status:\n{st.text[-2000:]}"


def test_T8_ready_timeout_exit2(stand, clean_cloud, tmp_path):
    r = StandRun(stand, probe_args("e2e-stand-a2-timeout", "probe_red.py", tmp_path, "--ready-timeout", "1"),
                 tmp_path, env=repos_env())
    code = r.wait(timeout=1800)
    assert code == 2, f"код {code}, ожидался 2 (таймаут готовности)"
    steps = stand_log_steps(tmp_path)
    ready_end = [c for _, n, e, c in steps if n == "ready" and e == "end"]
    assert ready_end and ready_end[0] not in ("", "0"), f"шаг ready не завершился ошибкой: {ready_end}"
    assert any(n == "delete" for _, n, _, _ in steps), "в stand.log нет шага delete"


def test_T9_no_api_key_exit2(stand, a2, clean_cloud, tmp_path):
    inv = read_env_file(inventory_path())
    inv["A2_API_KEY_VAR"] = "E2E_STAND_NO_SUCH_KEY"
    bad = tmp_path / "inventory.env"
    bad.write_text("".join(f"{k}={v}\n" for k, v in inv.items()), encoding="utf-8")
    r = run(["bash", stand, *probe_args("e2e-stand-a2-nokey", "probe_red.py", tmp_path / "out")],
            env={**repos_env(), "A2_TEST_INVENTORY": str(bad)}, timeout=300, check=False)
    assert r.code == 2, f"код {r.code}, ожидался 2\n{r.describe()}"
    assert "E2E_STAND_NO_SUCH_KEY" in r.text, "вывод не называет переменную ключа"
    assert not a2.servers(), "ВМ создана без ключа API"
