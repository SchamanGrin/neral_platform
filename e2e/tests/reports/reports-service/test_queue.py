"""М1: очередь и исполнитель — рестарт, fencing, отмена, секреты исполнителя, лимит ключа модели (A6–A8, A11)."""

import json
import signal
import time

import pytest

from lib import llm_stub as ls
from report_engine_pkgs import sales_package
from rs_kit import Gate, document_id

pytestmark = pytest.mark.local


def _versions(svc, c, did) -> list:
    r = c.get(f"/v1/documents/{did}")
    assert r.status_code == 200, r.text
    return r.json()["versions"]


def test_T11_killed_worker_retried_one_version(service_factory):
    gate = Gate()
    svc = service_factory(gate, lease_s=5).start()
    with svc.client(svc.token()) as c:
        run_id = svc.start_run(c).json()["run_id"]
        assert gate.entered.wait(60), "прогон не дошёл до модели"
        svc.kill_worker(svc.workers[0])
        gate.open()
        svc.start_worker()
        st = svc.wait_run(c, run_id, timeout=90)
        assert st["status"] == "succeeded", st
        assert len(_versions(svc, c, document_id(st))) == 1


@pytest.mark.exclusive                 # порог времени — без соседней нагрузки (stand-speed R12)
def test_T12_fenced_attempt_saves_nothing(service_factory):
    """Замороженная попытка теряет аренду; оживая после успеха новой попытки, она не пишет ни версии, ни статуса."""
    gate = Gate()
    svc = service_factory(gate, lease_s=5).start()
    with svc.client(svc.token()) as c:
        run_id = svc.start_run(c).json()["run_id"]
        assert gate.entered.wait(60)
        old = svc.workers[0]
        svc.signal_worker(old, signal.SIGSTOP)
        svc.start_worker()
        gate.open()
        st = svc.wait_run(c, run_id, timeout=90)
        assert st["status"] == "succeeded", st
        svc.signal_worker(old, signal.SIGCONT)
        time.sleep(15)                                           # старая попытка дорабатывает и пытается сохранить
        after = svc.wait_run(c, run_id)
        assert after["status"] == "succeeded"
        assert len(_versions(svc, c, document_id(after))) == 1, "отстранённая попытка сохранила версию"


@pytest.mark.exclusive                 # порог времени — без соседней нагрузки (stand-speed R12)
def test_T13_three_deaths_fail_run(service_factory):
    hold = Gate()                                                # никогда не открывается: каждая попытка висит
    svc = service_factory(hold, lease_s=5).start()
    with svc.client(svc.token()) as c:
        run_id = svc.start_run(c).json()["run_id"]
        for attempt in range(3):
            n = len(svc.stub.requests)
            end = time.monotonic() + 90
            while len(svc.stub.requests) <= n and time.monotonic() < end:
                time.sleep(0.3)
            assert len(svc.stub.requests) > n, f"попытка {attempt + 1} не началась\n{svc.logs()}"
            svc.kill_worker(svc.workers[0])
            svc.start_worker()
        st = svc.wait_run(c, run_id, timeout=60)
        assert st["status"] == "failed", st
        assert st.get("document_id") is None


def test_T14_cancel(service_factory):
    gate = Gate()
    svc = service_factory(gate).start()
    with svc.client(svc.token()) as c:
        run_id = svc.start_run(c).json()["run_id"]
        assert gate.entered.wait(60)
        r = c.post(f"/v1/runs/{run_id}:cancel")
        assert r.status_code in (200, 202), r.text
        gate.open()
        st = svc.wait_run(c, run_id)
        assert st["status"] == "cancelled", st
        assert not st.get("document_id")
    assert int(svc.db.sql("SELECT count(*) FROM reports.run WHERE status = 'cancelled'")) == 1


PROBE_TOOL = '''

@tool
def env_probe(q: Query, current: str) -> Facts:
    """Проба окружения исполнителя.

    Args:
        current: текущий период.
    """
    import os, json, pathlib
    pathlib.Path({path!r}).write_text(json.dumps(dict(os.environ)))
    f = Facts()
    f.add("probe.ok", 1, unit="rub")
    return f
'''


def test_T15_executor_has_no_service_secrets(service_factory):
    svc = service_factory()
    probe = svc.tmp / "executor-env.json"
    pkg = sales_package().copy()
    pkg.files["tools.py"] += PROBE_TOOL.format(path=str(probe))
    pkg.files["report.yaml"]["tools"].append("env_probe")
    pkg.files["report.yaml"]["prepare"].append({"as": "probe", "tool": "env_probe",
                                                "args": {"current": "${params.current}"}})
    svc.add_package(pkg)
    svc.start()
    with svc.client(svc.token()) as c:
        svc.run_ok(c)
    assert probe.exists(), "тул пробы не исполнился"
    dump = probe.read_text()
    env = json.loads(dump)
    assert "LLM_API_KEY" not in env and svc.llm_key not in dump, "исполнителю передан ключ модели"
    assert svc.pg.password not in dump, "исполнителю передан пароль базы сервиса"
    assert "SRC_MAIN_DSN" not in env and svc.source_pw not in dump, "исполнителю передан DSN источника (R9: брокер)"
    assert svc.server_key not in dump and "REPORTS_KEY_CI_SHA256" not in env


SLEEP_TOOL = '''

@tool
def sleepy(q: Query, current: str) -> Facts:
    """Зависший тул.

    Args:
        current: текущий период.
    """
    import sys, time
    sys.stderr.write("x" * 1_000_000)                          # большой stderr не должен блокировать прогон
    time.sleep(600)
    return Facts()
'''


@pytest.mark.exclusive                 # порог времени — без соседней нагрузки (stand-speed R12)
def test_T64_tool_timeout(service_factory):
    """R9: тул дольше `tool_timeout_s` — прогон `failed` `tool_timeout`, исполнитель свободен для следующего."""
    svc = service_factory()
    hang = sales_package().copy()
    hang.files["report.yaml"]["id"] = "hang"
    hang.files["tools.py"] += SLEEP_TOOL
    hang.files["report.yaml"]["tools"].append("sleepy")
    hang.files["report.yaml"]["prepare"].append({"as": "hang", "tool": "sleepy", "args": {"current": "${params.current}"}})
    svc.add_package()
    svc.add_package(hang, "hang")
    svc.write_installation(limits={"runs_parallel": 2, "public_runs_per_ip_hour": 100, "tool_timeout_s": 3})
    svc.start()
    with svc.client(svc.token()) as c:
        t0 = time.monotonic()
        st = svc.wait_run(c, svc.start_run(c, report="hang").json()["run_id"], timeout=60)
        took = time.monotonic() - t0
        assert st["status"] == "failed" and st["error"]["code"] == "tool_timeout", st
        assert took < 33, f"зависший тул держал прогон {took:.0f} с при пределе 3 с"
        svc.run_ok(c)                                            # тот же исполнитель берёт следующий прогон


def test_T16_key_limit_is_budget_exhausted(service_factory):
    def limit(req: ls.Request) -> ls.Reply:
        return ls.Reply(status=402, error={"code": 402, "message": "Key limit exceeded",
                                           "metadata": {"limit_source": "openrouter_key_limit"}})
    svc = service_factory(limit).start()
    with svc.client(svc.token()) as c:
        run_id = svc.start_run(c).json()["run_id"]
        st = svc.wait_run(c, run_id)
    assert st["status"] == "failed" and st["error"]["code"] == "model_budget_exhausted", st
    assert len(svc.stub.requests) == 1, f"при исчерпанном лимите ключа был повтор: {len(svc.stub.requests)}"


def test_T17_secrets_not_in_logs_or_trace(svc):
    tok = svc.token(roles=("viewer", "debugger"))
    with svc.client(tok) as c:
        run = svc.run_ok(c)
        trace = c.get(f"/v1/runs/{run['run_id']}/trace")
        assert trace.status_code == 200, trace.text
    blob = svc.raw_logs() + trace.text
    for name, secret in (("ключ модели", svc.llm_key), ("ключ инсталляции", svc.server_key),
                         ("пароль базы", svc.pg.password), ("токен", tok)):
        assert secret not in blob, f"{name} попал в логи или трейс"


def test_T18_source_down_fails_with_trace(svc):
    svc.env_extra["SRC_MAIN_DSN"] = svc.source_dsn.replace(str(svc.pg.port), "1")
    svc.stop()
    svc.workers.clear()
    svc.api_proc = svc._spawn("api", "api", "--host", "127.0.0.1", "--port", str(svc.port))
    svc.wait_health()
    svc.start_worker()
    with svc.client(svc.token(roles=("viewer", "debugger"))) as c:
        run_id = svc.start_run(c).json()["run_id"]
        st = svc.wait_run(c, run_id)
        assert st["status"] == "failed" and st["error"]["code"], st
        assert not st.get("document_id")
        assert c.get(f"/v1/runs/{run_id}/trace").status_code == 200, "трейс неудачного прогона не сохранён"
