"""ISO-01: свидетельства прерывания ВМ провайдером (не ручным stop) и перезапуска reaper'ом.

Две части:
- `judge_iso01` — чистая логика вердикта по ряду `Observation` (unit-тесты — `test_iso01_logic.py`);
- `observe` — ограниченный по времени наблюдатель для lab-ctl (stdlib): read-only опрос API через A3, ряд
  в защищённый журнал (600) и read-only summary; ничего не создаёт/не удаляет, сессию модели не держит.
  Запуск — `python3 iso01.py observe …` (см. README).

Свидетельства **независимы**, каждое взято из своего источника, ни одно не выводится из другого:
- **прерывание провайдером** = наблюдённый `STOPPED` после `RUNNING` **и** причина остановки от провайдера
  (`provider_stop`: операция `stop`/`shutdown` экземпляра, созданная **не** пользователем, с описанием/ошибкой
  прерывания — `PREEMPT`; см. `provider_stop_evidence`) **и** отсутствие ручной команды stop/shutdown на
  lab-ctl в интервале (`manual_stop=False`, журнал A3/reaper). Одно лишь время `stopped_at` или любой
  `status_message` причиной НЕ является: ручной stop даёт те же поля;
- **restart reaper'ом** = следующий `RUNNING` **с** записью reaper `started` в его журнале после остановки
  (`reaper_start_t`) **и** с фактической доступностью (`reachable=True`: ssh:22 отвечает);
- простой = от времени операции остановки провайдером до первого доступного RUNNING; если время операции
  неизвестно — от первого наблюдённого STOPPED.

PASS требует: полный ряд без пропусков > `MAX_GAP_S`, период ≥ `MIN_PERIOD_S` **до последней записи**
(внешний `now` ряд не продлевает), ≥1 доказанного прерывания с восстановлением, непрерывность до конца
(последнее наблюдение — RUNNING и доступно). Всё остальное — не PASS: `UNRECOVERED` (STOPPED без
восстановления), `NO_PREEMPTION` (25 ч без доказанного прерывания — ряд ничего не доказывает),
`INCOMPLETE` (пропуски/короткий период), `MANUAL_STOP_ONLY`. Порога «минимальной длины STOPPED» нет:
reaper штатно перезапускает за ~60 с, быстрая корректная остановка не отбрасывается.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MAX_GAP_S = 600          # пропуск наблюдения больше — ряд неполный
MIN_PERIOD_S = 25 * 3600  # ISO-01: ≥25 ч
OBSERVE_DEFAULT_S = 26 * 3600
OBSERVE_INTERVAL_S = 60
STATUSES = ("PASS", "INCOMPLETE", "NO_PREEMPTION", "UNRECOVERED", "MANUAL_STOP_ONLY", "EMPTY")


@dataclass
class Observation:
    t: float                        # время опроса (unix, UTC)
    status: str                     # RUNNING | STOPPED | ERROR | ...
    has_ip: bool = False
    reachable: bool | None = None   # ssh:22 отвечает (None — не проверялось)
    provider_stop: bool = False     # остановка доказана операцией провайдера (PREEMPT), не ручной stop
    stopped_at: float | None = None  # время операции остановки провайдером (не поле экземпляра)
    reaper_start_t: float | None = None  # время restart reaper (журнал reaper) после остановки, если ВМ запущена им
    manual_stop: bool = False       # в интервале с прошлого опроса была команда stop/shutdown (журнал ctl/A3)


@dataclass
class Preemption:
    t_running_before: float
    t_stopped_seen: float
    t_stopped_provider: float | None
    t_running_after: float | None
    t_reaper_start: float | None
    downtime_s: float | None        # от остановки провайдером (или первого STOPPED) до первого доступного RUNNING


@dataclass
class Iso01Verdict:
    status: str                     # PASS | INCOMPLETE | NO_PREEMPTION | UNRECOVERED | MANUAL_STOP_ONLY | EMPTY
    observed_s: float = 0.0
    gaps: int = 0
    preemptions: list[Preemption] = field(default_factory=list)
    manual_stops: int = 0
    why: str = ""

    def summary(self) -> dict:
        return {"status": self.status, "observed_s": round(self.observed_s), "gaps": self.gaps,
                "manual_stops": self.manual_stops,
                "preemptions": [{"stopped_at": iso(p.t_stopped_provider or p.t_stopped_seen),
                                 "reaper_start_at": iso(p.t_reaper_start) if p.t_reaper_start else None,
                                 "restored_after_s": round(p.downtime_s) if p.downtime_s is not None else None}
                                for p in self.preemptions],
                "why": self.why}


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> float | None:
    """ISO-время (с Z или +00:00) → unix UTC; иначе None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def reaper_start_times(log_text: str, aid: str) -> list[float]:
    """Времена строк `<ISO> <aid>: started (...)` журнала reaper (`reaper.log`, формат A4 `log_line`)."""
    out = []
    for line in log_text.splitlines():
        stamp, _, msg = line.partition(" ")
        if msg.startswith(f"{aid}: started"):
            ts = parse_iso(stamp)
            if ts is not None:
                out.append(ts)
    return out


def _recovery(obs_after: list[Observation], t_stop: float, reaper_starts: list[float]) -> tuple[float, float, float] | None:
    """Первое наблюдение RUNNING после STOPPED, для которого есть независимые свидетельства: строка reaper
    `started` в интервале (t_stop; t_obs] и доступность ssh:22. Иначе восстановление не доказано."""
    for o in obs_after:
        if o.status != "RUNNING":
            continue
        rs = [t for t in reaper_starts if t_stop < t <= o.t + 1]
        if rs and o.reachable:
            return o.t, rs[0], o.t
        if o.reachable and not rs:
            # RUNNING доступна, но reaper свою запись не оставил — кто запустил, неизвестно
            continue
    return None


def find_preemptions(obs: list[Observation], reaper_starts: list[float] | None = None) -> tuple[list[Preemption], int, int]:
    """Прерывания провайдером в ряду: STOPPED после RUNNING с provider_stop и без manual_stop; восстановление —
    только RUNNING с записью reaper `started` после остановки и доступностью. Возвращает (preemptions, manual,
    unproven): manual — ручные stop, unproven — STOPPED без свидетельства провайдера (не прерывание)."""
    pre, manual, unproven, i = [], 0, 0, 0
    while i < len(obs):
        o = obs[i]
        if o.status == "STOPPED" and i > 0 and obs[i - 1].status == "RUNNING":
            if o.manual_stop:
                manual += 1
            elif not o.provider_stop:
                unproven += 1
            else:
                # время берётся из доказанной операции остановки (не из поля экземпляра) и может на несколько секунд
                # отставать от опроса — сравнение с t наблюдения не нужно
                t_stop_provider = o.stopped_at
                rec = _recovery(obs[i + 1:], o.t, reaper_starts or [])
                pre.append(Preemption(obs[i - 1].t, o.t, t_stop_provider,
                                      rec[0] if rec else None, rec[1] if rec else None,
                                      ((rec[2] - (t_stop_provider or o.t)) if rec else None)))
        i += 1
    return pre, manual, unproven


def judge_iso01(obs: list[Observation], reaper_starts: list[float] | None = None, max_gap_s: float = MAX_GAP_S,
                min_period_s: float = MIN_PERIOD_S) -> Iso01Verdict:
    """Вердикт по ряду (сортируется по времени). Период — до последней записи; внешний `now` не используется."""
    obs = sorted(obs, key=lambda o: o.t)
    if not obs:
        return Iso01Verdict("EMPTY", why="наблюдений нет")
    t0, t1 = obs[0].t, obs[-1].t
    observed = t1 - t0
    gaps = sum(1 for a, b in zip(obs, obs[1:]) if b.t - a.t > max_gap_s)
    pre, manual, unproven = find_preemptions(obs, reaper_starts)
    if gaps:
        return Iso01Verdict("INCOMPLETE", observed, gaps, pre, manual, f"ряд неполный: пропусков {gaps} > {max_gap_s:.0f} с")
    if observed < min_period_s:
        return Iso01Verdict("INCOMPLETE", observed, gaps, pre, manual, f"период {observed/3600:.1f} ч < {min_period_s/3600:.0f} ч")
    unresolved = [p for p in pre if p.t_running_after is None]
    if unresolved:
        return Iso01Verdict("UNRECOVERED", observed, gaps, pre, manual,
                            f"прерывание без доказанного восстановления (запись reaper/доступность): {len(unresolved)}")
    last = obs[-1]
    if pre and (last.status != "RUNNING" or last.reachable is not True):
        return Iso01Verdict("UNRECOVERED", observed, gaps, pre, manual, "последнее наблюдение — не доступная RUNNING (хвост ряда не закрыт)")
    if not pre:
        if manual and not unproven:
            return Iso01Verdict("MANUAL_STOP_ONLY", observed, gaps, pre, manual, "наблюдались только ручные stop — прерывание провайдером не доказано")
        why = "прерываний провайдером не наблюдено" + (f"; STOPPED без свидетельства провайдера: {unproven}" if unproven else "") \
              + (f"; ручных stop: {manual}" if manual else "")
        return Iso01Verdict("NO_PREEMPTION", observed, gaps, pre, manual, why)
    return Iso01Verdict("PASS", observed, gaps, pre, manual, f"прерываний провайдером с восстановлением: {len(pre)}")


# --- наблюдатель для lab-ctl (stdlib): ограничен по времени, защищённый журнал, read-only summary; ничего не создаёт/не удаляет
PREEMPT_MARKS = ("preempt",)   # маркер причины в описании/ошибке операции остановки (регистронезависимый)


def provider_stop_evidence(vm: dict, stop_operation: dict | None = None) -> tuple[bool, float | None]:
    """Свидетельство провайдерского прерывания — **только** причина операции остановки, не время и не сам факт STOPPED.

    По контракту YC (docs/research/03-sandbox-yandex-cloud.md, «Прерываемые ВМ») прерываемая ВМ просто переходит
    в `STOPPED`; отдельного поля причины у экземпляра нет, а `stopped_at`/`status_message` есть у **любой**
    остановки, включая ручной `yc compute instance stop`. Поэтому поля экземпляра причиной не считаются.
    Доказательство — операция остановки, созданная провайдером (не пользователем): `stop_operation` — это ответ
    `operation get` последней операции `stop`/`shutdown` экземпляра; прерыванием считается только маркер
    `PREEMPT` в её `description`/`error.message`. Без такой операции → (False, None): свидетельства нет,
    ряд не доказывает прерывание (NOT_CHECKED/NO_PREEMPTION), а не «доказано».
    Возвращаемое время — `created_at`/`committed_at` доказанной операции; оно не выводится из ряда наблюдений."""
    op = stop_operation or {}
    text = " ".join(str(op.get(k) or "") for k in ("description", "error")) + " " + str((op.get("error") or {}).get("message") or "")
    if not any(mark in text.lower() for mark in PREEMPT_MARKS):
        return False, None
    return True, (parse_iso(op.get("created_at")) or parse_iso(op.get("committed_at")) or parse_iso(vm.get("stopped_at")))


def observe(vm_get, public_ip, state_dir: Path, aid: str, vm_id: str, duration_s: int, interval_s: int = OBSERVE_INTERVAL_S,
            ssh_cmd=None, log_path: Path | None = None, clock=time.time, sleep=time.sleep, run=subprocess.run,
            reaper_log: Path | None = None, manual_stop_log: Path | None = None, stop_operation_get=None) -> dict:
    """Опрос API (`vm_get(vm_id)` → dict, `public_ip(vm)`) каждые interval_s до duration_s (bounded). Каждая запись —
    Observation (JSON в журнал 600). `ssh_cmd(ip)` — команда проверки доступности или None. Свидетельства берутся
    из независимых источников: операция остановки от провайдера (`stop_operation_get(vm_id)` → `operation get`
    последней stop/shutdown экземпляра, причина PREEMPT — `provider_stop_evidence`), журнал reaper (`<aid>: started`),
    журнал ручных stop (A3/ctl: `--stop`/`shutdown`) — `manual_stop_log`, если задан. Если `stop_operation_get`
    не задан, свидетельства о причине нет — прерывание не доказывается (не подменяется полем `stopped_at`).
    Ошибки опроса — запись ERROR (ряд получает пропуск), не глотаются. Возвращает summary по журналу (verdict по факту)."""
    log_path = log_path or (state_dir / f"{aid}-iso01.jsonl")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    end = clock() + duration_s
    errors = 0
    prev_t = None
    try:
        while clock() < end:
            t0 = clock()
            try:
                vm = vm_get(vm_id) or {}
                status = vm.get("status") or "?"
                pstop, stopped_at = (False, None)
                if status == "STOPPED" and stop_operation_get is not None:
                    pstop, stopped_at = provider_stop_evidence(vm, stop_operation_get(vm_id))
                ip = public_ip(vm)
                reachable = _reachable(ssh_cmd(ip), status, run) if (status == "RUNNING" and ssh_cmd and ip) else None
                manual = _manual_stop_since(manual_stop_log, aid, prev_t, t0) if manual_stop_log else False
                o = Observation(t0, status, bool(ip), reachable, pstop, stopped_at, _last_reaper_start(reaper_log, aid), manual)
            except Exception as e:   # ошибка опроса — запись ERROR с классом ошибки (ряд получает пропуск)
                errors += 1
                o = Observation(t0, "ERROR", False, None, False, None, None, False)
                _log(fd, {"error": type(e).__name__, **asdict(o)})
                prev_t = t0
                sleep(max(1, interval_s - (clock() - t0)))
                continue
            _log(fd, asdict(o))
            prev_t = t0
            sleep(max(1, interval_s - (clock() - t0)))
    finally:
        os.close(fd)
    s = summarize(state_dir, aid, log_path, reaper_log=reaper_log)
    s["poll_errors"] = errors
    return s


def _log(fd: int, rec: dict) -> None:
    os.write(fd, (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8"))
    os.fsync(fd)


def _read_log(log_path: Path) -> list[dict]:
    try:
        return [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def _reachable(ssh_cmd: list[str] | None, status: str, run=subprocess.run) -> bool | None:
    """Доступность: ssh-команда завершилась 0 (BatchMode, ConnectTimeout в команде). Ошибка запуска/таймаут — False."""
    if not ssh_cmd or status != "RUNNING":
        return None
    try:
        p = run(list(ssh_cmd) + ["--", "true"], capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return p.returncode == 0


def _last_reaper_start(reaper_log: Path | None, aid: str) -> float | None:
    """Время последней записи reaper `<aid>: started` (независимое свидетельство restart); None — журнала нет."""
    if not reaper_log:
        return None
    try:
        ts = reaper_start_times(reaper_log.read_text(encoding="utf-8", errors="replace"), aid)
    except OSError:
        return None
    return ts[-1] if ts else None


def _manual_stop_since(manual_log: Path | None, aid: str, t_from: float | None, t_to: float) -> bool:
    """Ручная команда stop/shutdown ВМ aid в интервале (t_from; t_to] по журналу ctl/A3 — `manual_stop`."""
    if not manual_log:
        return False
    try:
        text = manual_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        stamp, _, msg = line.partition(" ")
        if aid in msg and ("stop" in msg.lower() or "shutdown" in msg.lower()):
            ts = parse_iso(stamp)
            if ts is not None and (t_from is None or ts > t_from) and ts <= t_to:
                return True
    return False


def summarize(state_dir: Path, aid: str, log_path: Path | None = None, reaper_log: Path | None = None) -> dict:
    """Read-only summary по журналу наблюдений: verdict + счётчики (без адресов/ID)."""
    log_path = log_path or (state_dir / f"{aid}-iso01.jsonl")
    recs = _read_log(log_path)
    obs = []
    for r in recs:
        r = dict(r)
        r.pop("error", None)
        try:
            obs.append(Observation(**r))
        except TypeError:
            continue
    starts = reaper_start_times(reaper_log.read_text(encoding="utf-8", errors="replace"), aid) if reaper_log and reaper_log.is_file() else None
    v = judge_iso01(obs, starts)
    return {**v.summary(), "records": len(obs), "first": iso(obs[0].t) if obs else None,
            "last": iso(obs[-1].t) if obs else None, "errors": sum(1 for o in obs if o.status == "ERROR"),
            "reaper_starts": len(starts) if starts is not None else None}


def _load_yc_vm():
    """A3 `e2e/stand/yc/yc_vm.py` — тот же путь, что `e03_kit.YC_VM_PY` (E2E_ROOT/stand/yc), не `tests/stand`."""
    import importlib.util
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import e03_kit as kit
    if not kit.YC_VM_PY.is_file():
        raise FileNotFoundError(f"A3 не найден: {kit.YC_VM_PY}")
    spec = importlib.util.spec_from_file_location("e03_yc_vm", kit.YC_VM_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _last_stop_operation(m, home, vm_id: str) -> dict | None:
    """Последняя операция stop/shutdown экземпляра (read-only `operation list` + `operation get`): по ней — причина.
    None — операций нет или список недоступен; тогда свидетельства о причине нет (NOT_CHECKED), не «доказано»."""
    try:
        ops = m.yc(m.run, home, "operation", "list", "--instance-id", vm_id) or []
    except Exception:
        return None
    stops = [o for o in ops if str(o.get("operation_type") or o.get("description") or "").lower() in ("stop", "shutdown")
             or "stop" in str(o.get("operation_type") or "").lower() or "shutdown" in str(o.get("operation_type") or "").lower()]
    if not stops:
        return None
    last = max(stops, key=lambda o: parse_iso(o.get("created_at")) or 0)
    try:
        return m.yc(m.run, home, "operation", "get", str(last.get("id")))
    except Exception:
        return last


def main(argv: list[str] | None = None) -> int:
    """Запуск на lab-ctl (таймер/отдельная сессия; сессию модели не держит): `python3 iso01.py observe --aid … --vm-id …`.
    Read-only к облаку (GET); требует те же предусловия, что cloud-блок, и отдельный opt-in `E03_OBSERVER=1`."""
    p = argparse.ArgumentParser(prog="iso01", description="ISO-01 bounded observer (read-only к облаку)")
    p.add_argument("cmd", choices=["observe", "summarize"])
    p.add_argument("--aid", required=True)
    p.add_argument("--vm-id", dest="vm_id")
    p.add_argument("--duration-s", dest="duration_s", type=int, default=OBSERVE_DEFAULT_S)
    p.add_argument("--interval-s", dest="interval_s", type=int, default=OBSERVE_INTERVAL_S)
    p.add_argument("--task-key", dest="task_key")
    p.add_argument("--known-hosts", dest="known_hosts")
    p.add_argument("--state-dir", dest="state_dir", default=os.environ.get("YC_VM_STATE_DIR") or "~/.local/state/neral-yc-vm")
    args = p.parse_args(argv)
    state_dir = Path(os.path.expanduser(args.state_dir))
    if args.cmd == "summarize":
        print(json.dumps(summarize(state_dir, args.aid, reaper_log=state_dir / "reaper.log"), ensure_ascii=False))
        return 0
    env = dict(os.environ)
    if (env.get("E03_OBSERVER") or "").strip() != "1":
        print("ISO-01 observer: E03_OBSERVER=1 не задан — наблюдение отключено (явный opt-in)", file=sys.stderr)
        return 2
    if not args.vm_id:
        print("ISO-01 observer: --vm-id обязателен (наблюдаем только конкретную ВМ прогона)", file=sys.stderr)
        return 2
    m = _load_yc_vm()
    # отказ по окружению — до чтения inventory и до какого-либо API: не lab-ctl / нет inventory → код 2
    if not _on_lab_ctl():
        print("ISO-01 observer: запуск не с lab-ctl", file=sys.stderr)
        return 2
    if not (env.get("NERAL_SANBOX_INVENTORY") or "").strip():
        print("ISO-01 observer: NERAL_SANBOX_INVENTORY не задан", file=sys.stderr)
        return 2
    inv = m.load_inventory(Path(env["NERAL_SANBOX_INVENTORY"]))
    cfg = m.check_inv(inv)
    ssh_cmd = None
    if args.task_key:
        known_hosts = Path(args.known_hosts) if args.known_hosts else state_dir / "e03-known-hosts"
        ssh_cmd = (lambda ip: _ssh_cmd(Path(args.task_key), known_hosts, ip))   # адрес — свежий из API на каждый опрос
    with m.yc_session(cfg) as home:
        vg = lambda vid: m.vm_get(m.run, home, vid)   # noqa: E731  — read-only GET через активную сессию
        # read-only: список операций экземпляра → последняя stop/shutdown → operation get (причина PREEMPT)
        sop = lambda vid: _last_stop_operation(m, home, vid)   # noqa: E731
        summary = observe(vg, m.public_ip, state_dir, args.aid, args.vm_id, args.duration_s, args.interval_s,
                          ssh_cmd=ssh_cmd, log_path=state_dir / f"{args.aid}-iso01.jsonl",
                          reaper_log=state_dir / "reaper.log", manual_stop_log=state_dir / "manual-stop.log",
                          stop_operation_get=sop)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary.get("status") == "PASS" else 1


def _ssh_cmd(task_key: Path, known_hosts: Path, ip: str) -> list[str]:
    """ssh-команда проверки доступности гостя (адрес — из API); только `true`, BatchMode, без agent."""
    return ["ssh", "-i", str(task_key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={known_hosts}", "-o", "LogLevel=ERROR", f"{m.VM_USER}@{ip}"]


def _on_lab_ctl() -> bool:
    import socket
    return (socket.gethostname() or "").split(".")[0] == "lab-ctl"


if __name__ == "__main__":
    sys.exit(main())
