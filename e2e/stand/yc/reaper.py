"""Reaper ВМ заданий Sandbox (A4, #6): перезапуск STOPPED до vm_deadline, удаление после него, остатки, status.

Минимальный внешний цикл поверх клиента A3 (`yc_vm.py`): systemd timer запускает `reap` раз в минуту
на lab-ctl; сервис/очередь/оркестратор не нужны. Провижининг не дублируется: reaper вызывает команды
`yc_vm` (cmd_start/cmd_destroy и те же вспомогательные функции) — тот же изолированный HOME, тот же
inventory.env, тот же state. Своего create/SSH здесь нет: create — A3 с лимитом каталога, гостевой
shutdown — C5.

Правила (по каждой ВМ каталога; ошибка одной не мешает остальным, общий код прохода ненулевой):

  `lab=assignment` + разборчивый `vm_deadline`: now >= deadline → destroy (даже STOPPED);
  STOPPED до срока → start через A3, адрес перечитывается в state A3. `assignment_id` из меток —
  недоверенный ввод: валидируется по правилу имени ВМ YC до формирования путей state/lock.
- start отклонён из-за ресурсов (ResourceExhausted/not enough resources — прерывание, повтор безопасен):
  серия подряд неудачных циклов на ВМ; после `YC_REAPER_MAX_STOPPED_STREAK` (по умолчанию 10) подряд —
  диагностический статус `stopped_unavailable`, попытки start **продолжаются до deadline** (порог
  «остановки» — не доказательство прерывания провайдером и не отказ от восстановления). Успешный start
  или destroy сбрасывает серию.
- наша ВМ обрабатывается под assignment-блокировкой A3 (flock): от свежей проверки владения и
  актуального deadline до записи результата — конкурентные CLI-команды и reaper не теряют state.
- после успешного start — необязательный хук обновления адреса: shell-команда из `YC_REAPER_IP_HOOK`,
  адрес и задание передаются в env `NERAL_VM_PUBLIC_IP`/`NERAL_ASSIGNMENT_ID` (сейчас хук не задан);
  вызов повторяется в следующих циклах, пока успешная доставка не зафиксирована в state reaper
  (`hook_ip`) — смена адреса вне reaper тоже доставляется; адрес в логи/вывод не попадает.
- без метки `lab`: ВМ с именем `task-*` или безымянные старше AGE_ORPHAN_S → адресное удаление
  остатка: свежий GET с **явной** перепроверкой критерия остатка (`is_orphan`: нет метки lab, имя task-*
  или безымянная, возраст, наш каталог) — lab=assignment и lab=foreign этим путём не удаляются (наша —
  только через A3 под assignment-блокировкой); vm_id — в защищённый state ДО запроса delete, operation_id —
  той же записью и не затирается пустым ответом на повторе; после delete — подтверждение GET NOT_FOUND и
  снятие записи; иные имена (Gitea и пр.) и молодые ВМ — не трогаются.
- наши метки, но неразборчивый `vm_deadline`/`created_at` — ошибка в `status`, безопасного удаления нет;
  чужие каталоги/метки не трогаются (перед изменением принадлежность перепроверяется, как в A3).

`status`: все ВМ каталога, остаток времени, счётчики наблюдённых STOPPED/рестартов (ручной stop не
выдавать за доказанное прерывание провайдером), ошибки, остатки, последний успешный reap. Код 1 — при
stale-успехе, текущих ошибках (`last_error` reaper/per-assignment, не снятых успехом),
`stopped_unavailable`, незакрытых orphan-удалениях или недоставленном адресе — даже если `last_success`
свежий (сигнал для CLI lab, C5; heartbeat гостя не используется).

State reaper — `<YC_VM_STATE_DIR>/.reaper.json` (600 в каталоге 700, вне git, атомарно, известные ID не
теряются, `last_success` не маскирует ошибки прохода; слияние вложенных ключей не стирает счётчики и
hook_ip). Журнал — `<YC_VM_STATE_DIR>/reaper.log` (600): время, ВМ (assignment_id/признак), действие,
причина/категория ошибки — без адресов, ID, путей и сырого stderr. Повтор `reap` безопасен;
перекрывающиеся запуски сериализованы flock-ом на весь проход; для нашей ВМ внутри прохода дополнительно
держится assignment-блокировка A3.

Коды выхода: 0 — ошибок нет; 1 — отказ/предупреждение без опасных последствий (stale status, серия
ресурс-ошибок, неразборчивые метки); 2 — ошибка cleanup/state/hook (остатки или недостоверный state).
Запуск: `python3 -I reaper.py reap|status` — см. README (установка на lab-ctl).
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
ORPHANS_KEY = "_orphans"                       # незакрытые удаления остатков: vm_id → {operation_id, ...}
                                               # (ключ с «_» не может быть assignment_id — имена не пересекаются)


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
    """Слияние счётчиков/ошибок ВМ во вложенный state `rs[aid]` — завершение шага. Существующие ключи
    (hook_ip, счётчики) СОХРАНЯЮТCЯ — обновляется только переданное. Ошибка записи останавливает
    завершение шага: сообщение record-стиля видно в stderr, код прохода — 2 (state недостоверен,
    «успех» не выдаётся за записанный)."""
    try:
        st = load_reaper_state(state_dir)
        cur = dict(st.get(aid)) if isinstance(st.get(aid), dict) else {}
        cur.update(kv)
        save_reaper_state(state_dir, **{aid: cur})
    except (OSError, json.JSONDecodeError) as e:
        print(f"reaper: state не записан ({type(e).__name__}) — {STATE_FILE} может отставать", file=sys.stderr, flush=True)
        raise ReaperError(f"{aid}: state reaper не записан — завершение шага остановлено", 2)


def aid_record(state_dir: Path, aid: str, **kv) -> None:
    """Та же запись слиянием перед отказом/порогом: ошибка не глотается (stderr), но исходный отказ
    не подменяется."""
    try:
        st = load_reaper_state(state_dir)
        cur = dict(st.get(aid)) if isinstance(st.get(aid), dict) else {}
        cur.update(kv)
        save_reaper_state(state_dir, **{aid: cur})
    except (OSError, json.JSONDecodeError) as e:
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


def max_stopped_streak() -> int:
    """Порог диагностического статуса stopped_unavailable: `YC_REAPER_MAX_STOPPED_STREAK`,
    по умолчанию 10 (конфигурация без правки кода). Порог НЕ прекращает попытки start — они
    продолжаются до deadline; статус лишь показывает устойчивый ресурсный отказ."""
    raw = (os.environ.get("YC_REAPER_MAX_STOPPED_STREAK") or "").strip()
    if not raw:
        return 10
    if not raw.isdigit() or int(raw) < 1:
        die(f"YC_REAPER_MAX_STOPPED_STREAK: целое >= 1, получено {raw!r}", 2)
    return int(raw)


# --- хук обновления адреса (после успешного start и в обычных циклах; сейчас хук не задан)
def run_ip_hook(ip: str, aid: str) -> str | None:
    """`YC_REAPER_IP_HOOK` (shell-строка) с env `NERAL_VM_PUBLIC_IP=<ip>` и `NERAL_ASSIGNMENT_ID=<aid>`.
    Возвращает категорию ошибки или None. Таймаут/ненулевой код хука не отменяют успех start (адрес
    уже в state A3) — reaper повышает код прохода до 2, а вызов повторяется в следующих циклах
    (см. `sync_ip_hook`). Адрес в stdout/stderr/журнал не попадает (stdin хука пуст, аргументом
    не передаётся; вывод хука не печатается)."""
    cmd = (os.environ.get("YC_REAPER_IP_HOOK") or "").strip()
    if not cmd:
        return None
    env = dict(os.environ, NERAL_VM_PUBLIC_IP=ip, NERAL_ASSIGNMENT_ID=aid)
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
                 "stop_streak", "stopped_seen", "restarts", "hook_ip", "hook_err", "unavailable",
                 "phase", "retained")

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
        self.hook_ip = None           # адрес, требующий доставки хуком (из state reaper)
        self.hook_err = None          # последняя ошибка хука в state reaper
        self.unavailable = False      # серия неудачных start достигла порога (диагностика status)
        self.phase = None             # review-retained: фаза доверенного controller из меток облака
        self.retained = False         # review-retained: диски сохранёны, автоудаления по сроку нет


def review_plan(vm: dict, now: int, labels: dict) -> VmPlan:
    """Явный opt-in жизненный цикл Lab (#42): решение только по метке lifecycle и фазе в облаке.
    STOPPED в фазах awaiting_review/review_running не стартует; после candidate_deadline нет удаления;
    неизвестная фаза/срок — ошибка без действия (fail closed). Legacy A3/A4 сюда не попадает."""
    aid = labels.get("assignment_id")
    pc = VmPlan("none", "", aid=aid if valid_aid(aid) else None, vm_id=vm.get("id"))
    pc.status = vm.get("status")
    pc.retained = True
    phase = labels.get("phase")
    pc.phase = phase
    cd = yc_vm.candidate_deadline_of(vm, {})
    if cd is not None:
        pc.deadline = cd
        pc.left_s = cd - now
    if not aid:
        return VmPlan("error", "метка lifecycle=review-retained без assignment_id")
    if not valid_aid(aid):
        return VmPlan("error", "assignment_id в метках review-retained недопустим (ограничения имени ВМ YC)",
                      vm_id=vm.get("id"))
    if phase not in yc_vm.REVIEW_PHASES:
        return VmPlan("error", f"review-retained: фаза {phase or '—'} неизвестна — безопасного действия нет",
                      aid=aid, vm_id=vm.get("id"))
    if phase == yc_vm.PHASE_DESTROYED:
        return VmPlan("error", "review-retained: ВМ в фазе destroyed существует — ручная сверка",
                      aid=aid, vm_id=vm.get("id"))
    if phase in (yc_vm.PHASE_AWAITING, yc_vm.PHASE_REVIEW):
        pc.reason = ("сдано, ожидает проверки: авто-старт и удаление не выполняются"
                     if phase == yc_vm.PHASE_AWAITING else "идёт проверка: reaper не вмешивается")
        return pc
    if phase == yc_vm.PHASE_DESTROYING:
        pc.reason = "удаление выполняет оператор: reaper не вмешивается"
        return pc
    # phase == active: кандидат работает; срок — конец его работы, не удаление
    if cd is None:
        return VmPlan("error", "review-retained: candidate_deadline неразборчив — безопасного действия нет",
                      aid=aid, vm_id=vm.get("id"))
    if now >= cd:
        return VmPlan("error", "review-retained: candidate_deadline истёк, фаза active — сдача не зафиксирована; "
                               "ВМ сохранена, автоудаления нет", aid=aid, vm_id=vm.get("id"))
    pc.reason = "фaза active до candidate_deadline"
    if vm.get("status") == "STOPPED":
        pc.action, pc.reason = "start", "STOPPED до candidate_deadline (фаза active)"
    return pc


def plan_for(vm: dict, now: int, rs: dict) -> VmPlan:
    """Правило: наша ВМ с разборчивым deadline — start/destroy; наша ВМ с адресом, требующим доставки
    хуком, — hook; ВМ без нашей lab-метки с именем `task-*` или безымянная старше AGE_ORPHAN_S —
    остаток (удалить); неразборчивые — error (безопасного удаления нет); чужие lab-метки, иные имена
    и молодые остатки — не трогаем."""
    labels = vm.get("labels") or {}
    aid = labels.get("assignment_id")
    if labels.get(yc_vm.LIFECYCLE_LABEL) is not None:
        # managed review-retained: только фазовая логика; TTL/автоудаление legacy сюда не применяются
        if labels.get("lab") != yc_vm.LABEL_LAB:
            return VmPlan("error", "метка lifecycle без lab=assignment — чужая ВМ, не трогаю",
                          vm_id=vm.get("id"))
        return review_plan(vm, now, labels)
    if labels.get("lab") == yc_vm.LABEL_LAB:
        if not aid:
            return VmPlan("error", "метка lab=assignment без assignment_id")
        if not valid_aid(aid):
            return VmPlan("error", "assignment_id в метках недопустим (ограничения имени ВМ YC) — пути state/lock не формируются", vm_id=vm.get("id"))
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
        p.hook_ip = st.get("hook_ip")
        p.hook_err = st.get("ip_hook_error")
        p.unavailable = p.stop_streak >= max_stopped_streak()
        if now >= dl:
            p.action, p.reason = "destroy", "deadline наступил"
        elif vm.get("status") == "STOPPED" or p.hook_ip:
            p.action, p.reason = "start", "STOPPED до срока" if vm.get("status") == "STOPPED" else "доставка адреса хуком"
        return p
    if is_orphan_name(vm) and "lab" not in labels:
        # ВМ без метки lab, но task-* или безымянная: остаток каталога (потерянный ответ Create, ADR-035)
        # — удаляем по возрасту; чужие имена (Gitea и пр.) и любые lab-метки — нет
        ts = created_ts(vm)
        if ts is None:
            return VmPlan("error", "остаток (task-*/безымянная) с неразборчивым created_at — возраст неизвестен", vm_id=vm.get("id"))
        if now - ts >= yc_vm.AGE_ORPHAN_S:
            return VmPlan("destroy", f"остаток без lab-метки (task-*/безымянная) старше {yc_vm.AGE_ORPHAN_S} с", vm_id=vm.get("id"))
        return VmPlan("none", f"остаток без lab-метки (task-*/безымянная) младше {yc_vm.AGE_ORPHAN_S} с", vm_id=vm.get("id"))
    # именованная не task-* без нашей метки (Gitea и пр.) или явная чужая lab-метка — не задания reaper
    return VmPlan("none", "не задания reaper (имя/чужие метки)", aid=aid if valid_aid(aid) else None, vm_id=vm.get("id"))


def is_orphan_name(vm: dict) -> bool:
    """Имя остатка: `task-*` или безымянная ВМ (критерий п.3 тела #6)."""
    name = vm.get("name") or ""
    return not name or name.startswith("task-")


def valid_aid(aid) -> bool:
    """`assignment_id` из меток облака — недоверенный ввод: допустим только по правилу имени ВМ YC
    (`yc_vm.AID_RE`, то же правило, что `yc_vm.check_aid`, но без die); иначе пути state/lock
    по нему не формируются."""
    return bool(aid) and yc_vm.AID_RE.fullmatch(aid) is not None


def is_orphan(vm: dict, now: int) -> bool:
    """Явный критерий остатка (не «план = destroy»): нет метки lab, имя task-*/безымянная, возраст
    достиг AGE_ORPHAN_S. ВМ с lab=assignment и истёкшим deadline тоже даёт destroy, но удаляется только
    через A3 под assignment-блокировкой, поэтому совпадения действия здесь недостаточно."""
    labels = vm.get("labels") or {}
    if "lab" in labels:
        return False
    if not is_orphan_name(vm):
        return False
    ts = created_ts(vm)
    return ts is not None and now - ts >= yc_vm.AGE_ORPHAN_S


def remember_orphan(state_dir: Path, vm_id: str, **kv) -> None:
    """Сохранить известные ID незакрытого удаления остатка в `rs[ORPHANS_KEY]` (600/700): слияние с
    имеющейся записью — пустой/неполный ответ на повторе не затирает ранее сохранённый operation_id."""
    known = load_reaper_state(state_dir).get(ORPHANS_KEY)
    known = dict(known) if isinstance(known, dict) else {}
    entry = dict(known.get(vm_id)) if isinstance(known.get(vm_id), dict) else {}
    entry.update({k: v for k, v in kv.items() if v})
    known[vm_id] = entry
    save_reaper_state(state_dir, **{ORPHANS_KEY: known})


def known_orphan_op(state_dir: Path, vm_id: str) -> str | None:
    entry = load_reaper_state(state_dir).get(ORPHANS_KEY)
    entry = entry.get(vm_id) if isinstance(entry, dict) else None
    return str(entry.get("operation_id")) if isinstance(entry, dict) and entry.get("operation_id") else None


# --- выполнение правила
def a3_code(fn, *args) -> int:
    """Вызов команды A3: её die/sys.exit — нормальный отказ A3 с кодом, а не падение reaper
    (остальные ВМ прохода и state reaper не должны пострадать)."""
    try:
        return fn(*args)
    except SystemExit as e:
        return int(e.code) if e.code is not None else 0


def destroy_unnamed(runner, home, cfg, state_dir, vm_id: str, name: str) -> None:
    """Адресное delete остатка (task-*/безымянного без lab) по vm_id. Перед delete — свежий GET с ЯВНОЙ
    перепроверкой критерия остатка (`is_orphan`: существует, наш каталог, нет метки lab, имя task-*/
    безымянная, возраст достигнут) — иначе ничего не делаем; совпадения действия плана недостаточно:
    lab=assignment с истёкшим deadline тоже даёт destroy, но удаляется только через A3 под
    assignment-блокировкой, lab=foreign — не трогается. vm_id — в `rs[ORPHANS_KEY]` ДО запроса delete
    (потерянный ответ/ошибка CLI не оставляют state без ID), operation_id — той же записью и не
    затирается пустым ответом на повторе. После delete — подтверждение GET NOT_FOUND и снятие записи.
    Неполные ответы и ошибки — не успех: запись остаётся, ID не теряются. Повтор безопасен."""
    vm = yc_vm.vm_get(runner, home, vm_id)
    if vm is None:
        # ВМ уже нет: закрыть запись (в т.ч. оставшуюся от прошлого прохода) и снять из orphan-state
        if load_reaper_state(state_dir).get(ORPHANS_KEY, {}).get(vm_id):
            save_reaper_state(state_dir, **{ORPHANS_KEY: {k: v for k, v in
                load_reaper_state(state_dir).get(ORPHANS_KEY, {}).items() if k != vm_id}})
        return
    if vm.get("folder_id") != cfg["folder"]:
        raise ReaperError(f"остаток {name}: ВМ в другом каталоге — не трогаю", 1)
    if not is_orphan(vm, int(time.time())):
        # не остаток по явному критерию: между list и GET ВМ получила метку lab (усыновление CLI) либо
        # изменились имя/возраст — путь остатка не удаляет ни lab=assignment, ни lab=foreign
        raise ReaperError(f"остаток {name}: при свежем GET ВМ больше не остаток (метка lab/имя/возраст) — не трогаю, пропуск цикла", 1)
    # известный vm_id — в state ДО запроса delete: потерянный ответ/отказ CLI не оставит state без ID
    remember_orphan(state_dir, vm_id, vm_name=name)
    try:
        op = yc_vm.yc(runner, home, "compute", "instance", "delete", "--id", vm_id, "--async")
    except yc_vm.YcVmError as e:
        record_reaper(state_dir, last_error=str(e))
        raise ReaperError(f"остаток {name}: delete отклонён ({e}) — vm_id сохранён", 2)
    op = op if isinstance(op, dict) else {}
    op_id = op.get("id")
    if op_id:
        # operation_id — в ту же запись (пустой ответ на повторе не затирает ранее сохранённый)
        remember_orphan(state_dir, vm_id, operation_id=op_id)
    op_id = op_id or known_orphan_op(state_dir, vm_id)
    if not op_id:
        raise ReaperError(f"остаток {name}: delete без operation_id — vm_id сохранён, повтор в следующем цикле", 2)
    try:
        op = yc_vm.op_wait(runner, home, op_id)
    except yc_vm.YcVmError as e:
        record_reaper(state_dir, last_error=str(e))
        raise ReaperError(f"остаток {name}: ожидание delete не завершилось ({e}) — ID сохранён", 2)
    err2 = yc_vm.op_error(op)
    if err2:
        record_reaper(state_dir, last_error=err2[0])
        raise ReaperError(f"остаток {name}: delete завершился ошибкой ({err2[0]}) — ID сохранён", 2)
    if yc_vm.vm_get(runner, home, vm_id) is not None:
        record_reaper(state_dir, last_error="ВМ не исчезла после delete")
        raise ReaperError(f"остаток {name}: ВМ не исчезла после delete — ID сохранён", 2)
    st = load_reaper_state(state_dir)
    rest = {k: v for k, v in st.get(ORPHANS_KEY, {}).items() if k != vm_id}
    if rest != st.get(ORPHANS_KEY):
        save_reaper_state(state_dir, **{ORPHANS_KEY: rest})


def deliver_hook(runner, home, cfg, state_dir, aid: str, p: VmPlan, ip: str) -> None:
    """Доставка адреса хуком (после успешного start или повтором за ошибкой): успех фиксируется
    в state reaper (`hook_ip` снят), ошибка — сохраняется и повторяется следующими циклами.
    state A3 не изменяется (адрес уже там)."""
    hook_err = run_ip_hook(ip, aid)
    if hook_err:
        # адрес и ошибка — в state reaper: вызов повторится следующими циклами (смена адреса вне
        # reaper тоже доставляется); без этого после успешного старта прокси остался бы со старым адресом
        aid_record(state_dir, aid, hook_ip=ip, ip_hook_error=hook_err)
        log_line(state_dir, f"{aid}: hook error ({hook_err})")
        raise ReaperError(f"{aid}: {hook_err} (адрес в state сохранён, доставка повторится)", 2)
    aid_update(state_dir, aid, hook_ip=None, ip_hook_error=None)
    log_line(state_dir, f"{aid}: адрес доставлен хуком")


def reap_vm(runner, home, cfg, state_dir, vm: dict, p: VmPlan) -> None:
    """Выполнить план для одной ВМ. Наша ВМ — под assignment-блокировкой A3 (flock): от свежей
    проверки владения и актуального deadline до записи результата — конкурентные CLI-команды
    не потеряют state. Остатки (без lab) — адресно под свежим GET. Ошибки — ReaperError; известные
    ID сохраняются до исключения."""
    aid = p.aid
    if p.action == "error":
        # неразборчивые метки/возраст: безопасного действия нет — это ошибка правил, не остаток
        log_line(state_dir, f"{aid or vm.get('name') or 'ВМ'}: ERROR ({p.reason})")
        raise ReaperError(f"{aid or vm.get('name') or 'ВМ'}: {p.reason}", 1)
    if p.action == "none":
        # чужие/молодые остатки/иные имена — ничего не делать
        return
    if not aid:
        # остаток без lab (vm_id без assignment_id): только адресное удаление
        if p.action != "destroy":
            raise ReaperError(f"остаток {vm.get('name') or '(безымянная)'}: непредвиденное действие {p.action}", 2)
        destroy_unnamed(runner, home, cfg, state_dir, p.vm_id, vm.get("name") or "(безымянная)")
        log_line(state_dir, f"остаток {vm.get('name') or '(безымянная)'}: destroyed ({p.reason})")
        print(f"reaper: остаток {vm.get('name') or '(безымянная)'}: удалён ({p.reason})")
        return
    with yc_vm.locked(state_dir, aid):
        # под блокировкой: перепроверить владение и актуальный deadline (конкурентный CLI мог всё изменить)
        st = yc_vm.load_state(state_dir, aid) or {}
        try:
            fresh = yc_vm.vm_of_aid(runner, home, cfg, st, aid, for_change=True)
        except SystemExit:
            raise ReaperError(f"{aid}: принадлежность ВМ не подтверждена (отказ A3) — не трогаю", 2)
        if fresh is None or fresh.get("id") != vm.get("id"):
            # ВМ исчезла/заменилась между list и действием — не угадываем, повтор в следующем цикле
            raise ReaperError(f"{aid}: ВМ изменилась между list и действием — пропуск цикла", 1)
        fresh_labels = fresh.get("labels") or {}
        fresh_dl = (yc_vm.candidate_deadline_of(fresh, {}) if p.retained
                    else unix_of(fresh_labels.get("vm_deadline")))
        if fresh_dl != p.deadline:
            what = "candidate_deadline" if p.retained else "vm_deadline"
            raise ReaperError(f"{aid}: {what} изменился между list и действием ({p.deadline} → {fresh_dl}) — пропуск цикла", 1)
        if p.retained and fresh_labels.get("phase") != p.phase:
            # фаза — часть того же доверенного контракта: смена между list и действием — не угадываем
            raise ReaperError(f"{aid}: фаза review-retained изменилась между list и действием "
                              f"({p.phase} → {fresh_labels.get('phase')}) — пропуск цикла", 1)
        if p.action == "destroy":
            # deadline из списка наступил; время движется только вперёд — под lock правило не меняется
            # (свежесть метки vm_deadline уже проверена выше)
            code = a3_code(yc_vm.cmd_destroy, runner, home, cfg, state_dir, aid)
            if code != 0:
                err = str((yc_vm.load_state(state_dir, aid) or {}).get("last_error") or "")
                raise ReaperError(f"{aid}: destroy не выполнен (код {code}: {err or 'без деталей'})", 2)
            aid_update(state_dir, aid, stop_streak=0, last_error=None)
            log_line(state_dir, f"{aid}: destroyed ({p.reason})")
            print(f"reaper: {aid}: удалена ({p.reason})")
            return
        if p.action == "start":
            hook_only = (fresh.get("status") != "STOPPED")
            if hook_only and not p.hook_ip:
                raise ReaperError(f"{aid}: правило start, но статус {fresh.get('status')} — пропуск цикла", 1)
            if not hook_only:
                code = a3_code(yc_vm.cmd_start, runner, home, cfg, state_dir, aid)
                if code == 0:
                    nst = yc_vm.load_state(state_dir, aid) or {}
                    ip = nst.get("public_ip")
                    aid_update(state_dir, aid, stopped_seen=(p.stopped_seen or 0) + 1,
                               restarts=(p.restarts or 0) + 1, stop_streak=0, last_error=None)
                    log_line(state_dir, f"{aid}: started ({p.reason})")
                    print(f"reaper: {aid}: запущена (до deadline {p.left_s} с)")
                    if ip:
                        deliver_hook(runner, home, cfg, state_dir, aid, p, ip)
                    return
                nst = yc_vm.load_state(state_dir, aid) or {}
                err = str(nst.get("last_error") or "")
                if code == 1 and ("ResourceExhausted" in err or "not enough resources" in err):
                    streak = (p.stop_streak or 0) + 1
                    unavailable = streak >= max_stopped_streak()
                    aid_record(state_dir, aid, stop_streak=streak, last_error=err)
                    log_line(state_dir, f"{aid}: start отклонён по ресурсам (серия {streak}"
                                        + (", stopped_unavailable" if unavailable else "") + ")")
                    raise ReaperError(f"{aid}: start отклонён по ресурсам (серия {streak} подряд)"
                                      + (" — stopped_unavailable" if unavailable else ""), 1)
                raise ReaperError(f"{aid}: start не выполнен (код {A3_EXIT_LABEL.get(code, code)}: {err or 'без деталей'})",
                                  1 if code == 1 else 2)
            # ВМ уже RUNNING, адрес требует доставки хуком (прошлый вызов не удался)
            if p.hook_ip:
                log_line(state_dir, f"{aid}: повтор доставки адреса ({p.hook_err or 'не доставлен'})")
                deliver_hook(runner, home, cfg, state_dir, aid, p, p.hook_ip)
            return
        # p.action == "none": до deadline, ничего не делать (внутри lock — только подтверждающие проверки)


A3_EXIT_LABEL = {1: "отказ без побочных эффектов", 2: "ошибка с остатками", 3: "unknown — ручная сверка"}


def reap(runner, home, cfg, state_dir) -> int:
    """Один проход по всем ВМ каталога. Код: 0 — чисто; 1 — ошибки правил; 2 — cleanup/state/hook.
    `last_success` обновляется только при полном успехе — не маскирует ошибки. План и исполнение
    каждой ВМ — в своём try: ошибка одной (включая OSError/повреждённый state) не мешает остальным."""
    now = int(time.time())
    vms = yc_vm.vm_list(runner, home)
    codes = []
    # незакрытые удаления остатков (rs[ORPHANS_KEY]): ВМ уже нет в каталоге → GET-подтверждение и снятие;
    # живые остатки закрываются в destroy_unnamed по плану
    rs_now = load_reaper_state(state_dir)
    orphans = rs_now.get(ORPHANS_KEY) if isinstance(rs_now.get(ORPHANS_KEY), dict) else {}
    listed_ids = {v.get("id") for v in vms}
    for vm_id, oentry in orphans.items():
        if vm_id not in listed_ids:
            oname = str((oentry or {}).get("vm_name") or "(безымянная)")
            try:
                destroy_unnamed(runner, home, cfg, state_dir, vm_id, oname)
                codes.append(0)
            except ReaperError as e:
                print(f"reaper: остаток {oname}: {e}", file=sys.stderr, flush=True)
                codes.append(e.code)
    for vm in vms:
        try:
            p = plan_for(vm, now, load_reaper_state(state_dir))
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
            # сообщения ReaperError уже содержат идентификатор (aid/остаток); серия ResourceExhausted
            # наращивается в reap_vm (по state A3) — здесь только журнал/вывод/код
            log_line(state_dir, f"{p.aid or vm.get('name') or 'ВМ'}: ERROR ({e})")
            print(f"reaper: {e}", file=sys.stderr, flush=True)
            codes.append(e.code)
        except (OSError, json.JSONDecodeError) as e:
            # журнал/state недоступны для этой ВМ: остальные всё равно очищаются, код — 2
            name = vm.get("name") or "ВМ"
            print(f"reaper: {name}: ошибка окружения/state ({type(e).__name__}) — остальные обрабатываются",
                  file=sys.stderr, flush=True)
            codes.append(2)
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
    """Отчёт: ВМ, остатки, счётчики, ошибки, последний успешный reap. Stale/текущие ошибки/остатки/
    stopped_unavailable → код 1, даже если last_success свежий: последние ошибки не маскируются."""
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
            if p.phase:
                parts.append(f"lifecycle=review-retained, phase={p.phase}")
                parts.append("диски сохранены: автоудаления по сроку нет")
            parts.append(human_left(p.left_s))
            if p.unavailable:
                parts.append(f"stopped_unavailable (серия неудачных start: {p.stop_streak})")
            elif p.stop_streak:
                parts.append(f"серия неудачных start: {p.stop_streak}")
            parts.append(f"наблюдённых STOPPED: {p.stopped_seen}, рестартов reaper: {p.restarts}"
                         " (ручной stop не доказывает прерывание провайдером)")
            if p.hook_ip:
                parts.append(f"адрес не доставлен хуком ({p.hook_err or 'вызов ещё не удался'}) — доставка повторится")
        else:
            parts.append(p.reason)
        print("; ".join(parts))
        if p.action == "error":
            problems.append(f"{name}: {p.reason}")
        if p.unavailable:
            problems.append(f"{name}: stopped_unavailable (серия {p.stop_streak} неудачных start) — попытки продолжаются до deadline")
        if p.hook_ip and p.hook_err:
            problems.append(f"{name}: адрес не доставлен хуком ({p.hook_err})")
    if not vms:
        print("ВМ каталога: нет")
    orphans = rs.get(ORPHANS_KEY) if isinstance(rs.get(ORPHANS_KEY), dict) else {}
    if orphans:
        print(f"незакрытые удаления остатков: {len(orphans)} — повтор в следующих циклах")
        problems.append(f"незакрытые удаления остатков: {len(orphans)}")
    last_ok = rs.get("last_success")
    if last_ok is None:
        problems.append("успешных проходов reaper не было")
    else:
        age = now - int(last_ok)
        stale = age > STALE_AFTER_PERIODS * REAP_PERIOD_S
        print(f"последний успешный reap: {age} с назад" + (" — STALE" if stale else ""))
        if stale:
            problems.append(f"reaper не завершался успешно дольше {STALE_AFTER_PERIODS} периодов ({REAP_PERIOD_S} с)")
    errs = {k: v.get("last_error") for k, v in rs.items()
            if isinstance(v, dict) and k != ORPHANS_KEY and v.get("last_error")}
    if rs.get("last_error"):
        errs["reaper"] = str(rs["last_error"])
    for k, v in sorted(errs.items()):
        print(f"ошибка [{k}]: {v}")
        # текущая (не снятая успехом) ошибка — ненулевой статус, даже если last_success свежий
        problems.append(f"ошибка [{k}]: {v}")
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
