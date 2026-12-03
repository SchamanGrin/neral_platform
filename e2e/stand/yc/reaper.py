"""Reaper ВМ заданий Sandbox (A4, #6): перезапуск STOPPED до vm_deadline, удаление после него, остатки, status.

Минимальный внешний цикл поверх клиента A3 (`yc_vm.py`): systemd timer запускает `reap` раз в минуту
на lab-ctl; сервис/очередь/оркестратор не нужны. Провижининг не дублируется: reaper вызывает команды
`yc_vm` (cmd_start/cmd_destroy и те же вспомогательные функции) — тот же изолированный HOME, тот же
inventory.env, тот же state. Своего create/SSH здесь нет: create — A3 с лимитом каталога, гостевой
shutdown — C5.

Правила (по каждой ВМ каталога; ошибка одной не мешает остальным, общий код прохода ненулевой):

- метка `lab=assignment` + разборчивый `vm_deadline`: now >= deadline → destroy (даже STOPPED);
  STOPPED до срока → start через A3, адрес перечитывается в state A3.
- start отклонён из-за ресурсов (ResourceExhausted/not enough resources — прерывание, повтор безопасен):
  серия подряд неудачных циклов на ВМ; после MAX_STOPPED_STREAK подряд — `stopped_unavailable`
  (start больше не предпринимается), ВМ доживает до deadline и удаляется. Успешный start или destroy
  сбрасывает серию. Порог «остановки» — не доказательство прерывания провайдером.
- после успешного start — необязательный хук обновления адреса: shell-команда из `YC_REAPER_IP_HOOK`,
  адрес передаётся в env `NERAL_VM_PUBLIC_IP` (сейчас хук не задан); адрес в логи/вывод не попадает.
- без метки `lab=assignment`: только **безымянные и без меток** (потерянный ответ Create, ADR-035)
  старше AGE_ORPHAN_S → адресное удаление; с именем, но без нашей метки (Gitea и пр.) — не трогаются.
- наши метки, но неразборчивый `vm_deadline`/`created_at` — ошибка в `status`, безопасного удаления нет;
  чужие каталоги/метки не трогаются (перед изменением принадлежность перепроверяется, как в A3).

`status`: все ВМ каталога, остаток времени, счётчики наблюдённых STOPPED/рестартов (ручной stop не
выдавать за доказанное прерывание провайдером), ошибки, остатки, последний успешный reap. Успеха нет
или он старше трёх периодов таймера → код 1 (сигнал для CLI lab, C5; heartbeat гостя не используется).

State reaper — `<YC_VM_STATE_DIR>/.reaper.json` (600 в каталоге 700, вне git, атомарно, известные ID не
теряются, `last_success` не маскирует ошибки прохода). Журнал — `<YC_VM_STATE_DIR>/reaper.log` (600):
время, ВМ (assignment_id/признак), действие, причина/категория ошибки — без адресов, ID, путей и сырого
stderr. Повтор `reap` безопасен; перекрывающиеся запуски сериализованы flock-ом на весь проход.

Коды выхода: 0 — ошибок нет; 1 — отказ/предупреждение без опасных последствий (stale status, серия
ресурс-ошибок, неразборчивые метки, порог); 2 — ошибка cleanup/state/hook (остатки или недостоверный
state). Запуск: `python3 -I reaper.py reap|status` — см. README (установка на lab-ctl).
"""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import yc_vm   # noqa: E402  тот же слой yc/изолированный HOME; запуск с -I не мешает явному sys.path

REAP_PERIOD_S = 60                             # период таймера systemd (A4); stale считается от него
STALE_AFTER_PERIODS = 3                        # нет успеха столько периодов → status код 1
STATE_FILE = ".reaper.json"                    # state reaper в каталоге state A3 (600, вне git)
LOG_FILE = "reaper.log"                        # журнал в том же каталоге (600)


class ReaperError(Exception):
    """Ошибка reaper: `code` — код выхода (1/2), сообщение — без адресов/ID/путей и сырого stderr."""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


def die(msg: str, code: int = 2) -> None:
    print(f"reaper: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# --- журнал и state reaper (каталог state уже проверен/700 через yc_vm.secure_state_dir)
def log_line(state_dir: Path, msg: str) -> None:
    """Строка журнала: время, ВМ, действие, причина. Ошибка журнала не глотается — видна в stderr
    (не подменяет исход прохода, как `yc_vm.record`)."""
    try:
        p = state_dir / LOG_FILE
        line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}\n"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"reaper: журнал не записан ({type(e).__name__}) — событие только в выводе", file=sys.stderr, flush=True)


def reaper_state_path(state_dir: Path) -> Path:
    return state_dir / STATE_FILE


def load_reaper_state(state_dir: Path) -> dict:
    p = reaper_state_path(state_dir)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def save_reaper_state(state_dir: Path, **kv) -> dict:
    """Атомарная запись 600 (mkstemp + fsync + replace, как `yc_vm.save_state`); известные ID не теряются,
    ошибка не стирает предыдущий state."""
    st = load_reaper_state(state_dir)
    st.update(kv)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".reaper.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, reaper_state_path(state_dir))
        os.chmod(reaper_state_path(state_dir), 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return st


def record_reaper(state_dir: Path, **kv) -> dict:
    """Запись state перед отказом: ошибка записи не глотается — сообщение в stderr, исходный отказ
    не подменяется (не маскируется успехом)."""
    try:
        return save_reaper_state(state_dir, **kv)
    except OSError as e:
        print(f"reaper: state не записан ({type(e).__name__}) — {STATE_FILE} может отставать", file=sys.stderr, flush=True)
        return load_reaper_state(state_dir) or {}


def aid_update(state_dir: Path, aid: str, **kv) -> None:
    """Слияние счётчиков/ошибок ВМ во вложенный state `rs[aid]` — завершение шага. Ошибка записи
    останавливает завершение шага: сообщение record-стиля видно в stderr, код прохода — 2
    (state недостоверен, «успех» не выдаётся за записанный)."""
    try:
        st = load_reaper_state(state_dir)
        cur = st.get(aid) if isinstance(st.get(aid), dict) else {}
        cur.update(kv)
        save_reaper_state(state_dir, **{aid: cur})
    except OSError as e:
        print(f"reaper: state не записан ({type(e).__name__}) — {STATE_FILE} может отставать", file=sys.stderr, flush=True)
        raise ReaperError(f"{aid}: state reaper не записан — завершение шага остановлено", 2)


def aid_record(state_dir: Path, aid: str, **kv) -> None:
    """Та же запись перед отказом/порогом: ошибка не глотается (stderr), но исходный отказ не подменяется."""
    try:
        st = load_reaper_state(state_dir)
        cur = st.get(aid) if isinstance(st.get(aid), dict) else {}
        cur.update(kv)
        save_reaper_state(state_dir, **{aid: cur})
    except OSError as e:
        print(f"reaper: state не записан ({type(e).__name__}) — {STATE_FILE} может отставать", file=sys.stderr, flush=True)


@contextmanager
def reaper_locked(state_dir: Path):
    """Единая блокировка reaper на весь проход: перекрывающиеся reap/status выстраиваются в очередь.
    Вызывается после `yc_vm.secure_state_dir`, поэтому каталог уже 700/наш."""
    with open(state_dir / ".reaper.lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --- разбор меток/возраста
def unix_of(s) -> int | None:
    """Разборчивое unix-время из метки (строка целиком — цифры); иначе None."""
    if s is None:
        return None
    s = str(s).strip()
    return int(s) if s.isdigit() else None


def created_ts(vm: dict) -> int | None:
    """created_at (RFC 3339) → unix; неразборчиво/нет — None (ошибка status, не удаление)."""
    raw = vm.get("created_at")
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


# --- хук обновления адреса (после успешного start; сейчас хук не задан)
def run_ip_hook(ip: str, aid: str) -> str | None:
    """`YC_REAPER_IP_HOOK` (shell-строка) с env `NERAL_VM_PUBLIC_IP=<ip>`. Возвращает категорию ошибки
    или None. Таймаут/ненулевой код хука не отменяют успех start (адрес уже в state A3) — reaper
    продолжает и повышает код прохода до 2. Адрес в stdout/stderr/журнал не попадает (stdin хука пуст,
    аргументом не передаётся; вывод хука не печатается)."""
    cmd = (os.environ.get("YC_REAPER_IP_HOOK") or "").strip()
    if not cmd:
        return None
    env = dict(os.environ, NERAL_VM_PUBLIC_IP=ip)
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env,
                           stdin=subprocess.DEVNULL, timeout=yc_vm.CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"хук адреса не завершился за {yc_vm.CLI_TIMEOUT:.0f} с"
    if p.returncode != 0:
        return f"хук адреса завершился с кодом {p.returncode}"
    return None


# --- правило по одной ВМ
class VmPlan:
    """Что делать с ВМ этого прохода (action: start/destroy/none/error) и что показывать в status."""

    __slots__ = ("action", "reason", "aid", "vm_id", "status", "deadline", "left_s",
                 "stop_streak", "stopped_seen", "restarts")

    def __init__(self, action: str, reason: str, aid: str | None = None, vm_id: str | None = None):
        self.action = action
        self.reason = reason
        self.aid = aid
        self.vm_id = vm_id
        self.status = None            # статус провайдера на момент списка
        self.deadline = None
        self.left_s = None
        self.stop_streak = 0
        self.stopped_seen = 0
        self.restarts = 0


def plan_for(vm: dict, now: int, rs: dict) -> VmPlan:
    """Правило: наша ВМ с разборчивым deadline — start/destroy; с именем без нашей метки — не трогаем;
    безымянная без меток старше AGE_ORPHAN_S — остаток (удалить); неразборчивые — error (безопасного
    удаления нет)."""
    labels = vm.get("labels") or {}
    name = vm.get("name") or ""
    aid = labels.get("assignment_id")
    if labels.get("lab") == yc_vm.LABEL_LAB:
        if not aid:
            return VmPlan("error", "метка lab=assignment без assignment_id")
        dl = unix_of(labels.get("vm_deadline"))
        if dl is None:
            return VmPlan("error", "vm_deadline неразборчив (не число) — безопасного удаления нет")
        st = rs.get(aid) if isinstance(rs.get(aid), dict) else {}
        p = VmPlan("none", "до deadline", aid=aid, vm_id=vm.get("id"))
        p.deadline = dl
        p.left_s = dl - now
        p.status = vm.get("status")
        p.stop_streak = int(st.get("stop_streak") or 0)
        p.stopped_seen = int(st.get("stopped_seen") or 0)
        p.restarts = int(st.get("restarts") or 0)
        if now >= dl:
            p.action, p.reason = "destroy", "deadline наступил"
        elif vm.get("status") == "STOPPED":
            if p.stop_streak >= yc_vm.MAX_STOPPED_STREAK:
                p.action, p.reason = "none", f"stopped_unavailable (серия неудачных start: {p.stop_streak})"
            else:
                p.action, p.reason = "start", "STOPPED до срока"
        return p
    if not name and not labels:
        # безымянная и без меток: потерянный ответ Create (ADR-035) — остаток каталога, а не чужая ВМ
        ts = created_ts(vm)
        if ts is None:
            return VmPlan("error", "безымянная ВМ с неразборчивым created_at — возраст неизвестен")
        if now - ts >= yc_vm.AGE_ORPHAN_S:
            return VmPlan("destroy", f"безымянная ВМ без меток старше {yc_vm.AGE_ORPHAN_S} с", vm_id=vm.get("id"))
        return VmPlan("none", f"безымянная ВМ без меток младше {yc_vm.AGE_ORPHAN_S} с", vm_id=vm.get("id"))
    # именованная без нашей метки (Gitea и пр.) или чужая lab-метка — не задания reaper
    return VmPlan("none", "не задания reaper (имя/чужие метки)", aid=aid or None, vm_id=vm.get("id"))


# --- выполнение правила
def a3_code(fn, *args) -> int:
    """Вызов команды A3: её die/sys.exit — нормальный отказ A3 с кодом, а не падение reaper
    (остальные ВМ прохода и state reaper не должны пострадать)."""
    try:
        return fn(*args)
    except SystemExit as e:
        return int(e.code) if e.code is not None else 0


def destroy_unnamed(runner, home, state_dir, vm_id: str) -> None:
    """Адресное delete безымянного остатка по vm_id (меток нет — команды A3 для него нет).
    Повтор безопасен (уже удалённой соответствуют NotFound-ошибки → ReaperError код 2 с категорией)."""
    try:
        op = yc_vm.yc(runner, home, "compute", "instance", "delete", "--id", vm_id, "--async")
    except yc_vm.YcVmError as e:
        record_reaper(state_dir, last_error=str(e))
        raise ReaperError(f"безымянная ВМ: delete отклонён ({e})", 2)
    op = op if isinstance(op, dict) else {}
    if not op.get("id"):
        record_reaper(state_dir, last_error="delete: в ответе нет operation_id")
        raise ReaperError("безымянная ВМ: delete без operation_id — повтор в следующем цикле", 2)
    try:
        op = yc_vm.op_wait(runner, home, op["id"])
    except yc_vm.YcVmError as e:
        record_reaper(state_dir, last_error=str(e))
        raise ReaperError(f"безымянная ВМ: ожидание delete не завершилось ({e})", 2)
    err = yc_vm.op_error(op)
    if err:
        record_reaper(state_dir, last_error=err[0])
        raise ReaperError(f"безымянная ВМ: delete завершился ошибкой ({err[0]})", 2)


def reap_vm(runner, home, cfg, state_dir, vm: dict, p: VmPlan) -> None:
    """Выполнить план для одной ВМ: перепроверка принадлежности → действие A3 → state/журнал/хук.
    Ошибки — ReaperError; известный vm_id и категория ошибки сохраняются до исключения."""
    aid = p.aid
    if aid:
        st = yc_vm.load_state(state_dir, aid) or {}
        try:
            fresh = yc_vm.vm_of_aid(runner, home, cfg, st, aid, for_change=True)
        except SystemExit:
            raise ReaperError(f"{aid}: принадлежность ВМ не подтверждена (отказ A3) — не трогаю", 2)
        if fresh is None or fresh.get("id") != vm.get("id"):
            # ВМ исчезла/заменилась между list и действием — не угадываем, повтор в следующем цикле
            raise ReaperError(f"{aid}: ВМ изменилась между list и действием — пропуск цикла", 1)
    if p.action == "start":
        if vm.get("status") != "STOPPED":
            raise ReaperError(f"{aid}: правило start, но статус {vm.get('status')} — пропуск цикла", 1)
        code = a3_code(yc_vm.cmd_start, runner, home, cfg, state_dir, aid)
        if code == 0:
            nst = yc_vm.load_state(state_dir, aid) or {}
            ip = nst.get("public_ip")
            aid_update(state_dir, aid, stopped_seen=(p.stopped_seen or 0) + 1,
                       restarts=(p.restarts or 0) + 1, stop_streak=0, last_error=None)
            log_line(state_dir, f"{aid}: started ({p.reason})")
            print(f"reaper: {aid}: запущена (до deadline {p.left_s} с)")
            if ip:
                hook_err = run_ip_hook(ip, aid)
                if hook_err:
                    aid_record(state_dir, aid, ip_hook_error=hook_err)
                    log_line(state_dir, f"{aid}: hook error ({hook_err})")
                    raise ReaperError(f"{aid}: {hook_err} (адрес в state сохранён)", 2)
            return
        nst = yc_vm.load_state(state_dir, aid) or {}
        err = str(nst.get("last_error") or "")
        if code == 1 and ("ResourceExhausted" in err or "not enough resources" in err):
            streak = (p.stop_streak or 0) + 1
            unavailable = streak >= yc_vm.MAX_STOPPED_STREAK
            aid_record(state_dir, aid, stop_streak=streak, last_error=err)
            log_line(state_dir, f"{aid}: start отклонён по ресурсам (серия {streak}"
                                + (", stopped_unavailable" if unavailable else "") + ")")
            raise ReaperError(f"{aid}: start отклонён по ресурсам (серия {streak} подряд)"
                              + (" — stopped_unavailable" if unavailable else ""), 1)
        raise ReaperError(f"{aid}: start не выполнен (код {A3_EXIT_LABEL.get(code, code)}: {err or 'без деталей'})",
                          1 if code == 1 else 2)
    if p.action == "destroy":
        if aid:
            code = a3_code(yc_vm.cmd_destroy, runner, home, cfg, state_dir, aid)
            if code != 0:
                err = str((yc_vm.load_state(state_dir, aid) or {}).get("last_error") or "")
                raise ReaperError(f"{aid}: destroy не выполнен (код {code}: {err or 'без деталей'})", 2)
        else:
            destroy_unnamed(runner, home, state_dir, p.vm_id)
        if aid:
            aid_update(state_dir, aid, stop_streak=0, last_error=None)
        log_line(state_dir, f"{aid or 'безымянная'}: destroyed ({p.reason})")
        print(f"reaper: {aid or 'безымянная'}: удалена ({p.reason})")
        return
    if p.action == "error":
        log_line(state_dir, f"{aid or vm.get('name') or 'ВМ'}: ERROR ({p.reason})")
        raise ReaperError(f"{aid or vm.get('name') or 'ВМ'}: {p.reason}", 1)


A3_EXIT_LABEL = {1: "отказ без побочных эффектов", 2: "ошибка с остатками", 3: "unknown — ручная сверка"}


def reap(runner, home, cfg, state_dir) -> int:
    """Один проход по всем ВМ каталога. Код: 0 — чисто; 1 — ошибки правил; 2 — cleanup/state/hook.
    `last_success` обновляется только при полном успехе — не маскирует ошибки."""
    now = int(time.time())
    vms = yc_vm.vm_list(runner, home)
    codes = []
    for vm in vms:
        p = plan_for(vm, now, load_reaper_state(state_dir))
        try:
            reap_vm(runner, home, cfg, state_dir, vm, p)
            codes.append(0)
        except yc_vm.YcVmError as e:
            # ошибка API A3: категория (без сырого stderr) — в state/журнал/вывод
            if p.aid:
                aid_record(state_dir, p.aid, last_error=str(e))
            log_line(state_dir, f"{p.aid or vm.get('name') or 'ВМ'}: ERROR ({e})")
            print(f"reaper: {p.aid or vm.get('name') or 'ВМ'}: {e}", file=sys.stderr, flush=True)
            codes.append(e.code if e.code in (1, 2) else 2)
        except ReaperError as e:
            # сообщения ReaperError уже содержат идентификатор (aid/безымянная) — без двойного префикса
            if p.aid and p.action == "start" and "ResourceExhausted" in str(e):
                cur = load_reaper_state(state_dir).get(p.aid)
                cur = cur if isinstance(cur, dict) else {}
                streak = int(cur.get("stop_streak") or 0) + 1
                aid_record(state_dir, p.aid, stop_streak=streak, last_error=str(e))
            log_line(state_dir, f"{p.aid or vm.get('name') or 'ВМ'}: ERROR ({e})")
            print(f"reaper: {e}", file=sys.stderr, flush=True)
            codes.append(e.code)
    max_code = max(codes, default=0)
    if max_code == 0:
        save_reaper_state(state_dir, last_success=now, last_error=None)
        print(f"reaper: проход завершён ({len(vms)} ВМ каталога), ошибок нет")
        return 0
    save_reaper_state(state_dir, last_attempt=now, last_error=f"проход с ошибками (код {max_code})")
    print(f"reaper: проход завершён с ошибками (код {max_code})")
    return max_code


# --- status (без изменений облака/state)
def human_left(left_s: int | None) -> str:
    if left_s is None:
        return "?"
    if left_s <= 0:
        return "ПРОСРОЧЕНА"
    return f"{left_s // 3600}:{left_s % 3600 // 60:02d}:{left_s % 60:02d} до deadline"


def status(runner, home, cfg, state_dir) -> int:
    """Отчёт: ВМ, остатки, счётчики, ошибки, последний успешный reap. Stale/проблемы → код 1."""
    now = int(time.time())
    rs = load_reaper_state(state_dir)
    vms = yc_vm.vm_list(runner, home)
    problems = []
    for vm in sorted(vms, key=lambda x: str(x.get("name"))):
        p = plan_for(vm, now, rs)
        name = vm.get("name") or "(безымянная)"
        parts = [f"ВМ {name}: {vm.get('status')}"]
        if p.aid:
            parts.append(f"assignment_id={p.aid}")
            parts.append(human_left(p.left_s))
            if p.stop_streak:
                parts.append(f"серия неудачных start: {p.stop_streak}"
                             + (" — stopped_unavailable" if p.stop_streak >= yc_vm.MAX_STOPPED_STREAK else ""))
            parts.append(f"наблюдённых STOPPED: {p.stopped_seen}, рестартов reaper: {p.restarts}"
                         " (ручной stop не доказывает прерывание провайдером)")
        else:
            parts.append(p.reason)
        print("; ".join(parts))
        if p.action == "error":
            problems.append(f"{name}: {p.reason}")
    if not vms:
        print("ВМ каталога: нет")
    last_ok = rs.get("last_success")
    if last_ok is None:
        problems.append("успешных проходов reaper не было")
    else:
        age = now - int(last_ok)
        stale = age > STALE_AFTER_PERIODS * REAP_PERIOD_S
        print(f"последний успешный reap: {age} с назад" + (" — STALE" if stale else ""))
        if stale:
            problems.append(f"reaper не завершался успешно дольше {STALE_AFTER_PERIODS} периодов ({REAP_PERIOD_S} с)")
    errs = {k: v.get("last_error") for k, v in rs.items() if isinstance(v, dict) and v.get("last_error")}
    if rs.get("last_error"):
        errs["reaper"] = str(rs["last_error"])
    for k, v in sorted(errs.items()):
        print(f"ошибка [{k}]: {v}")
    if problems:
        for s in problems:
            print(f"внимание: {s}")
        return 1
    return 0


# --- вход
def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("reap", "status"):
        die("использование: reaper.py reap|status", 2)
    cmd = argv[1]
    inv_path = Path(os.environ.get("NERAL_SANBOX_INVENTORY")
                    or (HERE.parent.parent.parent / "devops" / "servers" / "neral-sanbox" / "inventory.env"))
    if not inv_path.is_file():
        die("нет inventory.env (NERAL_SANBOX_INVENTORY) — см. e2e/stand/yc/README.md (установка на lab-ctl)", 2)
    state_dir = Path(os.environ.get("YC_VM_STATE_DIR") or os.path.expanduser("~/.local/state/neral-yc-vm"))
    yc_vm.check_state_dir(state_dir)
    try:
        inv = yc_vm.load_inventory(inv_path)
    except OSError as e:
        die(f"inventory.env не читается ({type(e).__name__})", 2)
    cfg = yc_vm.check_inv(inv)
    try:
        with yc_vm.yc_session(cfg) as home:
            yc_vm.check_folder(yc_vm.run, home, cfg)     # каталог = neral-sanbox, до любых обращений к ВМ
            yc_vm.secure_state_dir(state_dir)
            with reaper_locked(state_dir):
                if cmd == "reap":
                    return reap(yc_vm.run, home, cfg, state_dir)
                return status(yc_vm.run, home, cfg, state_dir)
    except yc_vm.YcVmError as e:
        die(str(e), e.code)
    except json.JSONDecodeError:
        die("state повреждён (не-JSON) — ручная сверка", 2)
    except OSError as e:
        die(f"ошибка окружения ({type(e).__name__}): yc/state недоступны", 2)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
