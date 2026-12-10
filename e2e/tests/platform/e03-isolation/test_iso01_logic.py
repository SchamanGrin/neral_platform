"""Логика вердикта ISO-01 (`iso01.judge_iso01`) и наблюдателя (`iso01.observe`) — без облака: прерывание
провайдером отличимо от ручного stop и от STOPPED без свидетельства; PASS требует независимых свидетельств
провайдерской остановки, restart reaper и доступности; неполный/короткий ряд, хвост, отсутствие свидетельств — не PASS."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

import iso01
from iso01 import Observation, judge_iso01, reaper_start_times

H = 3600
T0 = 1790000000.0


def series(n, step, status=lambda i: "RUNNING", **kw):
    """Ряд наблюдений; kw-поля — значение или функция(i). reachable по умолчанию: RUNNING → True."""
    out = []
    for i in range(n):
        st = status(i)
        fields = {k: (v(i) if callable(v) else v) for k, v in kw.items()}
        fields.setdefault("reachable", st == "RUNNING")
        out.append(Observation(T0 + i * step, st, has_ip=st == "RUNNING", **fields))
    return out


def preemption_series(stop_i=1200, stop_n=3, starts=None, provider=True, reachable_after=True, n=26 * 60):
    """26 ч ежеминутно; STOPPED на stop_i..stop_i+stop_n-1; restart reaper через 2 мин после STOPPED (reaper.log)."""
    def st(i):
        return "STOPPED" if stop_i <= i < stop_i + stop_n else "RUNNING"
    def pstop(i):
        return st(i) == "STOPPED" and provider
    def sat(i):
        return T0 + stop_i * 60 if st(i) == "STOPPED" else None
    def rea(i):
        return reachable_after or i < stop_i
    obs = series(n, 60, st, provider_stop=pstop, stopped_at=sat, reachable=rea)
    starts = starts if starts is not None else [T0 + (stop_i + 2) * 60 + 20]
    return obs, starts


# --- вердикт
def test_empty_is_not_pass():
    assert judge_iso01([]).status == "EMPTY"


def test_full_period_no_stop_is_no_preemption():
    v = judge_iso01(series(26 * 60, 60))
    assert v.status == "NO_PREEMPTION" and v.observed_s >= 25 * H and not v.preemptions


def test_provider_preemption_with_reaper_restart_and_reachability_is_pass():
    obs, starts = preemption_series(stop_i=20 * 60)
    v = judge_iso01(obs, starts)
    assert v.status == "PASS", v.why
    assert len(v.preemptions) == 1
    p = v.preemptions[0]
    assert p.t_reaper_start is not None and p.t_stopped_provider == T0 + 20 * 60 * 60
    assert p.downtime_s == 180 and p.t_running_after == T0 + (20 * 60 + 3) * 60


def test_pass_needs_all_three_evidences():
    obs, starts = preemption_series()
    # нет свидетельства провайдера (STOPPED без stopped_at/status_message)
    assert judge_iso01(obs, starts).status == "PASS"
    o2, s2 = preemption_series(provider=False)
    assert judge_iso01(o2, s2).status == "NO_PREEMPTION" and "без свидетельства" in judge_iso01(o2, s2).why
    # нет записи reaper started
    o3, _ = preemption_series()
    v3 = judge_iso01(o3, [])
    assert v3.status == "UNRECOVERED" and "восстановления" in v3.why
    # RUNNING после STOPPED, но недоступна (ssh не отвечает)
    o4, s4 = preemption_series(reachable_after=False)
    assert judge_iso01(o4, s4).status == "UNRECOVERED"
    # запись reaper есть, но раньше остановки (другой, старый restart) — не свидетельство
    o5, _ = preemption_series()
    assert judge_iso01(o5, [T0 + 5 * 60]).status == "UNRECOVERED"


def test_manual_stop_is_not_preemption():
    def st(i):
        return "STOPPED" if 100 <= i < 103 else "RUNNING"
    obs = series(26 * 60, 60, st, manual_stop=lambda i: 100 <= i <= 103, provider_stop=lambda i: 100 <= i < 103,
                 stopped_at=lambda i: T0 + 100 * 60 if 100 <= i < 103 else None)
    v = judge_iso01(obs, [T0 + 103 * 60])
    assert v.status == "MANUAL_STOP_ONLY" and v.manual_stops == 1 and not v.preemptions


def test_short_observation_is_incomplete_even_with_preemption():
    obs, starts = preemption_series(stop_i=100, n=3 * 60)
    v = judge_iso01(obs, starts)
    assert v.status == "INCOMPLETE" and "период" in v.why and len(v.preemptions) == 1


def test_gap_makes_series_incomplete():
    obs = [o for i, o in enumerate(series(26 * 60, 60)) if not (1000 <= i < 1020)]
    v = judge_iso01(obs)
    assert v.status == "INCOMPLETE" and v.gaps == 1 and "пропусков" in v.why


def test_stopped_at_end_is_unrecovered_not_pass():
    """STOPPED до конца ряда: восстановления нет — не PASS (раньше давал PASS с downtime=None)."""
    def st(i):
        return "STOPPED" if i >= 25 * 60 else "RUNNING"
    obs = series(26 * 60, 60, st, provider_stop=lambda i: i >= 25 * 60, stopped_at=lambda i: T0 + 25 * 60 * 60 if i >= 25 * 60 else None)
    v = judge_iso01(obs, [])
    assert v.status == "UNRECOVERED" and v.preemptions[0].downtime_s is None


def test_running_but_unreachable_tail_is_not_pass():
    """Последнее наблюдение RUNNING, но ssh не отвечает — хвост ряда не закрыт."""
    obs, starts = preemption_series(stop_i=1200)
    obs[-1].reachable = False
    assert judge_iso01(obs, starts).status == "UNRECOVERED"


def test_now_does_not_extend_period():
    """Период — до последней записи: короткий ряд не «продлевается» текущим временем."""
    obs = series(3 * 60, 60)
    assert judge_iso01(obs).observed_s == 3 * 60 * 60 - 60
    assert judge_iso01(obs).status == "INCOMPLETE"


def test_fast_correct_stop_is_counted():
    """Reaper штатно перезапускает за ~60 с: одиночный STOPPED между опросами — прерывание, не «переход»."""
    obs, starts = preemption_series(stop_i=1000, stop_n=1)
    v = judge_iso01(obs, starts)
    assert v.status == "PASS", v.why and v.preemptions[0].downtime_s == 60


def test_two_preemptions_counted():
    def st(i):
        return "STOPPED" if (600 <= i < 603 or 1200 <= i < 1207) else "RUNNING"
    obs = series(26 * 60, 60, st, provider_stop=lambda i: st(i) == "STOPPED", stopped_at=lambda i: T0 + (600 if 600 <= i < 603 else 1200) * 60 if st(i) == "STOPPED" else None)
    starts = [T0 + 602 * 60 + 30, T0 + 1206 * 60 + 30]
    v = judge_iso01(obs, starts)
    assert v.status == "PASS" and len(v.preemptions) == 2
    assert [p.downtime_s for p in v.preemptions] == [180, 420]


def test_summary_has_no_raw_addresses():
    obs, starts = preemption_series(stop_i=600, stop_n=3)
    s = judge_iso01(obs, starts).summary()
    assert "stopped_at" in s["preemptions"][0] and "reaper_start_at" in s["preemptions"][0]
    assert set(s) == {"status", "observed_s", "gaps", "manual_stops", "preemptions", "why"}


def test_reaper_start_times_parses_log_format():
    log = ("2026-12-03T18:00:00Z e03-a: started (STOPPED до срока)\n"
           "2026-12-03T18:01:00Z e03-b: started (STOPPED до срока)\n"
           "2026-12-03T18:02:00Z e03-a: destroyed (deadline наступил)\n")
    ts = reaper_start_times(log, "e03-a")
    assert len(ts) == 1 and ts[0] == iso01.parse_iso("2026-12-03T18:00:00Z")
    assert ts[0] == 1798000000.0 - 1798000000.0 + ts[0]   # число (не строка), без локальной зоны
    assert reaper_start_times(log, "e03-a")[0] == iso01.parse_iso("2026-12-03T18:00:00+00:00")


# --- наблюдатель: bounded, журнал 600, ошибки опроса — записи ERROR, свидетельства из независимых источников
class FakeClock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_observe_is_bounded_writes_600_log_and_summary(tmp_path):
    clk = FakeClock()
    states = iter(["RUNNING"] * 2 + ["STOPPED"] * 2 + ["RUNNING"] * 3)
    stopped_at = iso01.iso(T0 + 2 * 60 + 10)

    def vm_get(vid):
        st = next(states)
        vm = {"status": st, "network_interfaces": [{"primary_v4_address": {"one_to_one_nat": {"address": "192.0.2.9"}}}]} if st == "RUNNING" else {"status": st}
        if st == "STOPPED":
            vm["stopped_at"] = stopped_at
        return vm

    (tmp_path / "reaper.log").write_text(f"{iso01.iso(T0 + 3 * 60 + 30)} e03-a: started (STOPPED до срока)\n")
    s = iso01.observe(vm_get, lambda vm: (vm.get("network_interfaces") or [{}])[0].get("primary_v4_address", {}).get("one_to_one_nat", {}).get("address"),
                      tmp_path, "e03-a", "vm-x", duration_s=7 * 60, interval_s=60, ssh_cmd=lambda ip: ["true"],
                      clock=clk, sleep=clk.sleep, run=lambda c, **kw: _proc(0), reaper_log=tmp_path / "reaper.log",
                      # причина — из операции остановки провайдера (PREEMPT), не из поля экземпляра stopped_at (ревью 6dba2ed)
                      stop_operation_get=lambda vid: {"description": "Instance preempted", "created_at": stopped_at})
    log = tmp_path / "e03-a-iso01.jsonl"
    assert log.is_file() and stat.S_IMODE(os.stat(log).st_mode) == 0o600
    recs = [json.loads(l) for l in log.read_text().splitlines()]
    assert [r["status"] for r in recs] == ["RUNNING", "RUNNING", "STOPPED", "STOPPED", "RUNNING", "RUNNING", "RUNNING"]
    assert recs[2]["provider_stop"] is True and recs[2]["stopped_at"] == iso01.parse_iso(stopped_at)
    assert recs[4]["reaper_start_t"] == iso01.parse_iso(iso01.iso(T0 + 3 * 60 + 30)) and recs[4]["reachable"] is True
    assert s["status"] == "INCOMPLETE" and s["records"] == 7
    # простой = от stopped_at (T0+130) до первого доступного RUNNING (T0+240)
    assert s["preemptions"][0]["restored_after_s"] == 110
    assert s["reaper_starts"] == 1 and s["poll_errors"] == 0 and "192.0.2.9" not in json.dumps(s)


class _Proc:
    returncode = 0


def _proc(code):
    p = _Proc()
    p.returncode = code
    return p


def test_observe_poll_error_is_logged_not_swallowed(tmp_path):
    clk = FakeClock()
    calls = []

    def vm_get(vid):
        calls.append(vid)
        if len(calls) == 2:
            raise RuntimeError("yc: код 7, PermissionDenied 192.0.2.1")
        return {"status": "RUNNING"}

    s = iso01.observe(vm_get, lambda vm: None, tmp_path, "e03-a", "vm-x", duration_s=3 * 60, interval_s=60,
                      clock=clk, sleep=clk.sleep)
    recs = [json.loads(l) for l in (tmp_path / "e03-a-iso01.jsonl").read_text().splitlines()]
    assert recs[1]["status"] == "ERROR" and recs[1]["error"] == "RuntimeError" and "192.0.2.1" not in json.dumps(recs)
    assert s["poll_errors"] == 1 and s["errors"] == 1 and len(calls) == 3


def test_observe_stops_at_duration_even_if_api_hangs_in_time(tmp_path):
    """Bounded: число опросов = duration/interval, не больше; после deadline цикл завершается."""
    clk = FakeClock()
    n = iso01.observe(lambda vid: {"status": "RUNNING"}, lambda vm: None, tmp_path, "e03-a", "vm-x", duration_s=5 * 60, interval_s=60,
                      clock=clk, sleep=clk.sleep)
    assert n["records"] == 5 and clk.t <= T0 + 5 * 60 + 1


def test_provider_stop_evidence_requires_preempt_operation_not_stopped_at():
    """Ревью 6dba2ed: `stopped_at`/`status_message` есть у любой остановки, включая ручную — причиной не являются.
    Доказательство — только операция остановки провайдера с маркером PREEMPT; иначе свидетельства нет."""
    stopped = {"status": "STOPPED", "stopped_at": "2026-12-03T18:00:00Z", "status_message": "Preempted by Yandex Cloud"}
    # отрицательный контроль: ручной stop — те же поля экземпляра, операции PREEMPT нет → НЕ доказано
    assert iso01.provider_stop_evidence(stopped) == (False, None)
    assert iso01.provider_stop_evidence(stopped, {}) == (False, None)
    assert iso01.provider_stop_evidence(stopped, None) == (False, None)
    # операция остановки без маркера прерывания (пользовательский stop) → НЕ доказано
    assert iso01.provider_stop_evidence(stopped, {"description": "Stop instance", "created_at": "2026-12-03T18:00:00Z"}) == (False, None)
    # доказанная операция провайдера: маркер PREEMPT, время — из операции, не из поля экземпляра
    op = {"description": "Instance preempted", "created_at": "2026-12-03T17:59:40Z"}
    assert iso01.provider_stop_evidence(stopped, op) == (True, iso01.parse_iso("2026-12-03T17:59:40Z"))
    # маркер в тексте ошибки операции (preemption отдаётся как ошибка операции)
    op_err = {"error": {"message": "PREEMPTED: instance was preempted"}, "committed_at": "2026-12-03T17:59:45Z"}
    assert iso01.provider_stop_evidence(stopped, op_err) == (True, iso01.parse_iso("2026-12-03T17:59:45Z"))
    # время операции неразборчиво — доказательство есть, время берётся из поля экземпляра (не из ряда)
    assert iso01.provider_stop_evidence(stopped, {"description": "PREEMPT", "created_at": "garbage"}) == (True, iso01.parse_iso("2026-12-03T18:00:00Z"))
    assert iso01.provider_stop_evidence({"status": "STOPPED"}) == (False, None)
    assert iso01.provider_stop_evidence({"stopped_at": "garbage"}) == (False, None)


def test_load_yc_vm_resolves_real_a3_module_not_tests_stand():
    """Ревью 6dba2ed: путь к A3 — `e2e/stand/yc/yc_vm.py` (как `e03_kit.YC_VM_PY`), не несуществующий `e2e/tests/stand`."""
    m = iso01._load_yc_vm()
    assert Path(m.__file__).resolve() == iso01_e03_kit().YC_VM_PY.resolve()
    assert m.__file__.endswith("e2e/stand/yc/yc_vm.py") and Path(m.__file__).is_file()
    assert callable(m.vm_get) and callable(m.yc_session) and callable(m.public_ip)


def iso01_e03_kit():
    import e03_kit
    return e03_kit


def test_observe_without_stop_operation_source_does_not_prove_preemption(tmp_path):
    """Наблюдатель без источника операции остановки не подменяет причину полем `stopped_at`: STOPPED → unproven, не PASS."""
    clk = FakeClock()
    states = iter(["RUNNING", "STOPPED", "STOPPED", "RUNNING"] * 5)
    def vm_get(vid):
        st = next(states)
        return {"status": st, "stopped_at": iso01.iso(T0 + 61)} if st == "STOPPED" else {"status": st}
    obs = iso01.observe(vm_get, lambda vm: None, tmp_path, "e03-a", "vm-x", duration_s=20 * 60, interval_s=60, clock=clk, sleep=clk.sleep)
    recs = [json.loads(l) for l in (tmp_path / "e03-a-iso01.jsonl").read_text().splitlines()]
    stopped = [r for r in recs if r["status"] == "STOPPED"]
    assert stopped and all(r["provider_stop"] is False and r["stopped_at"] is None for r in stopped)
    assert obs["status"] in ("NO_PREEMPTION", "INCOMPLETE", "UNRECOVERED") and obs["status"] != "PASS"


def test_observe_uses_stop_operation_as_preemption_evidence(tmp_path):
    """Положительный контроль: источник операций отдаёт PREEMPT → в журнале provider_stop=True и время операции."""
    clk = FakeClock()
    states = iter(["RUNNING", "STOPPED", "RUNNING"] * 5)
    def vm_get(vid):
        st = next(states)
        return {"status": st, "stopped_at": iso01.iso(T0 + 61)} if st == "STOPPED" else {"status": st}
    def stop_op(vid):
        return {"description": "Instance preempted", "created_at": iso01.iso(T0 + 61)}
    iso01.observe(vm_get, lambda vm: None, tmp_path, "e03-a", "vm-x", duration_s=5 * 60, interval_s=60, clock=clk, sleep=clk.sleep,
                  stop_operation_get=stop_op)
    recs = [json.loads(l) for l in (tmp_path / "e03-a-iso01.jsonl").read_text().splitlines()]
    stopped = [r for r in recs if r["status"] == "STOPPED"]
    assert stopped and all(r["provider_stop"] is True and r["stopped_at"] == iso01.parse_iso(iso01.iso(T0 + 61)) for r in stopped)


def test_manual_stop_log_marks_observation(tmp_path):
    clk = FakeClock()
    ml = tmp_path / "manual-stop.log"
    ml.write_text(f"{iso01.iso(T0 + 30)} e03-a: yc_vm stop (operator)\n")
    states = iter(["RUNNING", "STOPPED", "RUNNING"])

    def vm_get(vid):
        st = next(states)
        return {"status": st, "stopped_at": iso01.iso(T0 + 61)} if st == "STOPPED" else {"status": st}

    s = iso01.observe(vm_get, lambda vm: None, tmp_path, "e03-a", "vm-x", duration_s=3 * 60, interval_s=60, clock=clk, sleep=clk.sleep,
                      manual_stop_log=ml)
    recs = [json.loads(l) for l in (tmp_path / "e03-a-iso01.jsonl").read_text().splitlines()]
    assert recs[1]["manual_stop"] is True
