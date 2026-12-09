"""Lifecycle ВМ заданий Sandbox в каталоге `neral-sanbox` Яндекс Облака: create/status/start/destroy/list.

Минимальный клиент по мотивам `e2e/stand/a2/a2.py` (A3, #5): stdlib + `yc` CLI 1.29.0 с `--format json`
(REST поверх IAM-токена потребовал бы выдачу токена из ключа SA — лишний код с криптографией и временем
жизни; yc CLI уже делает это сам). Не сервис и не универсальный провайдер: только ВМ заданий BI Lab.

Атомарность `name`/`labels` в YC `Instance.Create` (ADR-035): имя `task-<assignment_id>` и метки
`lab=assignment`, `assignment_id`, `vm_deadline` передаются **в самом создании** (в отличие от A2, где имя
ставится PATCH после POST). Корреляция потерянного Create — только по `labels.assignment_id`, потому что
имя и метки входят в сам Create. Диски: загрузочный network-ssd 40 ГБ из образа `ubuntu-2404-lts`
(фактический `image_id` получается `get-latest-from-family` **до** Create и передаётся в `--create-boot-disk
image-id=<id>` — state фиксирует именно тот образ, из которого ВМ реально создана), `auto-delete=true` —
при удалении ВМ диски уходят вместе с ней.

Сеть (ADR-038): перед Create читается единственная сеть `default` каталога (не одна — отказ), её подсеть
зоны и группа `task-vm` той же сети; в `--network-interface` уходят реальные `subnet-id` и ID группы
(yc принимает ID, а не имена; `default-sg` не используется никогда). `--folder-id` каталога передаётся явно
и проверяется по имени (`neral-sanbox`) до любых изменений — см. `check_folder`.

Безопасность: SA-токен в изолированном `HOME` на время команды (как `devops/servers/neral-sanbox/infra.py`),
конфиг владельца не читается и не меняется, временный каталог удаляется в `finally` (без `ignore_errors`).
Публичный адрес ВМ — только в state (600, вне git, fsync), в вывод/логи не попадает: там только assignment_id,
имя ВМ, зоны, статусы и категория ошибки (без сырого stderr `yc`). Известные ID — тоже только в state.
Каталог state отклоняется внутри рабочей копии git — путь разрешается (symlink, `..`) до проверки;
существующий каталог принимается только с безопасными правами/владельцем (права чужого каталога
не меняются), новый dedicated создаётся 700.
Изменения (create/start/destroy) идут под flock на assignment — конкурентные запуски не теряют state.

Лимит ВМ (A4, #6): свежий Create отвергается, когда **всех** ВМ каталога (любых имён и владельцев)
достигнуто `YC_VM_MAX_INSTANCES` (по умолчанию 3). Проверка лимита и Create — под **общей** межпроцессной
блокировкой create (flock `.create.lock` в каталоге state): конкурентные create разных assignment не
обходят лимит. Усыновление уже существующей своей ВМ (ветка выше) и start/destroy лимит не проверяют.

Команды (env: `NERAL_SANBOX_INVENTORY` → inventory.env с YC_SA_KEY_FILE/YC_FOLDER_ID/YC_CLOUD_ID,
`YC_VM_STATE_DIR` — каталог state вне git):

  create <assignment_id> <vm_deadline> [--zone ru-central1-a] [--mode legacy|review-retained]
                                                                  заказать ВМ; метки, preemptible,
                                                                  2 vCPU/8 ГБ, task-vm, NAT IPv4, metadata без токенов;
                                                                  review-retained: аргумент — конец работы
                                                                  кандидата, автоудаления по сроку нет
  status <assignment_id>   статус ВМ (API + state), без изменений и без адреса
  start <assignment_id>    включить STOPPED (legacy: до vm_deadline; review-retained: только phase active)
  finish <assignment_id>   review-retained: закрыть сдачу — phase awaiting_review, ВМ STOPPED, диски сохранены
  review-start <assignment_id>  review-retained: запустить среду проверяющего (candidate-доступ не возвращается)
  destroy <assignment_id>  удалить ВМ по vm_id (или по метке), дождаться 404; review-retained — только после finish
  list                     все ВМ каталога с метками и остатком до vm_deadline

Коды выхода: 0 — успех; 1 — отказ без побочных эффектов; 2 — ошибка с остатками; 3 — `unknown`,
ручная сверка (повторное создание запрещено). Ошибка не стирает state.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --- параметры ВМ (фиксированы контрактом #5: ADR-034/039, ADR-036)
PLATFORM = "standard-v3"                # Intel Ice Lake
CORES, CORE_FRACTION, MEMORY = 2, 100, 8
DISK_GB = 40
IMAGE_FAMILY = "ubuntu-2404-lts"        # семейство публичного каталога standard-images (#5: Ubuntu 24.04)
VM_USER = "ubuntu"
SSH_PUBKEY_FILE = "task_vm_id_ed25519.pub"   # публичный ключ ВМ заданий, рядом со скриптом (или TASK_VM_SSH_PUBKEY)
LABEL_LAB = "assignment"                # labels: lab=assignment, assignment_id=<id>, vm_deadline=<unix>
# Явный opt-in жизненного цикла Lab (#42): legacy A3/A4 (срок удаления vm_deadline и reaper) не меняется;
# review-retained живёт по candidate_deadline и фазе доверенного controller, автоудаления по сроку нет.
MODE_LEGACY, MODE_REVIEW = "legacy", "review-retained"
LIFECYCLE_LABEL = "lifecycle"          # labels.lifecycle=MODE_REVIEW отличает managed ВМ от legacy A3/A4
PHASE_ACTIVE = "active"                 # кандидат работает (сдача ещё не зафиксирована)
PHASE_AWAITING = "awaiting_review"      # сдано: ВМ STOPPED, диски сохранены, авто-старт/удаление запрещены
PHASE_REVIEW = "review_running"         # среду запустил проверяющий (только операторский вход)
PHASE_DESTROYING = "destroying"         # оператор удаляет вручную; reaper не вмешивается
PHASE_DESTROYED = "destroyed"           # удаление подтверждено
REVIEW_PHASES = (PHASE_ACTIVE, PHASE_AWAITING, PHASE_REVIEW, PHASE_DESTROYING, PHASE_DESTROYED)
CANDIDATE_DEADLINE_LABEL = "candidate_deadline"
SEC_GROUP = "task-vm"
FOLDER_MUST = "neral-sanbox"            # каталог — только этот (п. 8 контракта), проверяется по имени до изменений
ZONE_DEFAULT, ZONE_SPARE = "ru-central1-a", "ru-central1-d"
ZONES = ("ru-central1-a", "ru-central1-d", "ru-central1-e", "ru-central1-f")   # зоны реальных подсетей default (ADR-038)
MO_OPTS = {"gce-http-token": "disabled", "aws-v1-http-token": "disabled", "aws-v2-http-token": "disabled",
           "gce-http-endpoint": "enabled"}   # *HttpToken=DISABLED: metadata не отдаёт токены SA (ADR-037)
CLI_TIMEOUT = 120.0                     # один вызов yc: hung-процесс не подвешивает ожидание операции
OP_TIMEOUT, READY_TIMEOUT = 300.0, 300.0   # операции YC и выход ВМ в RUNNING
MAX_STOPPED_STREAK = 10                 # подряд неудачных запусков STOPPED (ResourceExhausted) → stopped_unavailable (A4)
AGE_ORPHAN_S = 600                      # возраст безымянной ВМ без метки lab, после которого она — остаток (A4)

GRPC_NUM = {1: "Cancelled", 2: "Unknown", 3: "InvalidArgument", 4: "DeadlineExceeded", 5: "NotFound",
            6: "AlreadyExists", 7: "PermissionDenied", 8: "ResourceExhausted", 9: "FailedPrecondition",
            10: "Aborted", 11: "OutOfRange", 12: "Unimplemented", 13: "Internal", 14: "Unavailable",
            15: "DataLoss", 16: "Unauthenticated"}
GRPC_CODES = frozenset(GRPC_NUM.values())


class YcVmError(Exception):
    """Ошибка клиента: `code` — код выхода (1/2/3), сообщение — без сырого stderr и данных окружения."""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


def die(msg: str, code: int = 2) -> None:
    print(f"yc-vm: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# --- изолированная сессия yc (как devops/servers/neral-sanbox/infra.py, без импорта его кода)
def run(cmd: list[str], home: Path, timeout: float = CLI_TIMEOUT) -> str:
    """Запуск `yc` с HOME=временный каталог: конфиг — <home>/.config/yandex-cloud/, конфиг владельца не трогается.
    Не 0 — исключение YcVmError; таймаут — тоже (неопределённый процесс не оставляет висеть ожидание).
    Сырой stderr в сообщение не попадает (в нём бывают ID, пути, адреса)."""
    env = dict(os.environ, HOME=str(home), YC_CONFIG_PATH=str(home / "config.yaml"))  # YC_CONFIG_PATH — про запас
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise YcVmError("yc не ответил за лимит времени — состояние неопределённое", 3)
    if p.returncode != 0:
        raise YcVmError(cli_error(cmd, p.returncode, p.stderr, p.stdout))
    return p.stdout


CLI_WORDS = frozenset(("config", "set", "compute", "instance", "image", "operation", "get", "list",
                       "get-latest-from-family", "create", "start", "delete", "add-labels", "metadata",
                       "options", "vpc", "network", "subnet", "security-group", "resource-manager", "folder"))


def cli_error(cmd: list[str], code: int, err: str, out: str) -> str:
    """`yc <подкоманда>: код <N>[, <код gRPC>]` — значения аргументов (ID, пути, адреса) не печатаются."""
    op = []
    for w in cmd[1:]:
        if w not in CLI_WORDS:
            break
        op.append(w)
    grpc = grpc_code(err) or grpc_code(out)
    if grpc == "ResourceExhausted":
        return f"yc {' '.join(op)}: код {code}, {grpc} — not enough resources"
    return f"yc {' '.join(op)}: код {code}" + (f", {grpc}" if grpc else "")


def grpc_code(text: str) -> str | None:
    """Код gRPC из текста ошибки yc: числовой (`code = 8`) или словесный (`code = ResourceExhausted`)."""
    m = re.search(r"\bcode = (\w+)", text or "")
    if not m:
        return None
    w = m.group(1)
    if w.isdigit() and int(w) in GRPC_NUM:
        return GRPC_NUM[int(w)]
    return w if w in GRPC_CODES else None


def yc(runner, home: Path, *args: str):
    """`yc <args> --format json` → JSON (пустой вывод — None)."""
    out = runner(["yc", *args, "--format", "json"], home).strip()
    try:
        return json.loads(out) if out else None
    except json.JSONDecodeError:
        # ответ yc повреждён — состояние неопределённое; сырой текст не печатаем
        raise YcVmError("yc вернул не-JSON ответ — состояние неопределённое", 3)


def yc_home() -> Path:
    return Path(tempfile.mkdtemp(prefix="yc-a3-yc-vm-"))


def yc_profile(runner, home: Path, cfg: dict) -> None:
    yc(runner, home, "config", "set", "service-account-key", cfg["key"])
    yc(runner, home, "config", "set", "folder-id", cfg["folder"])
    yc(runner, home, "config", "set", "cloud-id", cfg["cloud"])


@contextmanager
def yc_session(cfg: dict):
    """Изолированный HOME с профилем SA: удаляется в finally (профиль с путём к ключу не остаётся в /tmp).
    Ошибки удаления видны — ignore_errors не используется."""
    home = yc_home()
    try:
        yc_profile(run, home, cfg)
        yield home
    finally:
        shutil.rmtree(home)   # ошибка удаления временного профиля — явный сбой, не глотать


# --- инвентарь
def load_inventory(path: Path) -> dict:
    """KEY=VALUE без интерпретации shell (в значениях бывает `|` и пр.)."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def check_inv(inv: dict) -> dict:
    """Отказ до первого обращения к API: ключ SA (файл 600), каталог, облако."""
    for k in ("YC_SA_KEY_FILE", "YC_FOLDER_ID", "YC_CLOUD_ID"):
        if not (inv.get(k) or "").strip():
            die(f"{k} не задан (inventory.env neral-sanbox)", 2)
    key = Path(inv["YC_SA_KEY_FILE"])
    if not key.is_file():
        die("YC_SA_KEY_FILE: файла нет", 2)
    mode = key.stat().st_mode & 0o777
    if mode != 0o600:
        die(f"YC_SA_KEY_FILE: права {oct(mode)}, нужен 600", 2)
    return {"key": str(key), "folder": inv["YC_FOLDER_ID"].strip(), "cloud": inv["YC_CLOUD_ID"].strip()}


def check_folder(runner, home: Path, cfg: dict) -> None:
    """Каталог по имени — только `neral-sanbox` (п. 8 контракта): проверяется по `folder get` **до изменений**.
    Иначе профиль/инвентарь с чужим folder-id позволил бы усыновить/изменить соседнюю ВМ другого каталога."""
    folder = yc(runner, home, "resource-manager", "folder", "get", "--id", cfg["folder"]) or {}
    if folder.get("name") != FOLDER_MUST:
        die(f"YC_FOLDER_ID — не каталог {FOLDER_MUST} (проверка по имени до обращений к ВМ)", 2)


# --- state: <state_dir>/<assignment_id>.json, 600, вне git; запись под flock
def check_state_dir(p: Path) -> None:
    """State содержит публичный адрес ВМ — каталог не должен попадать в git (вывод — без путей).
    Путь **разрешается** (symlink, `..`) до обхода родителей: ссылка или обход не маскируют рабочую
    копию. Признак рабочей копии — `.git`-файл (gitdir: …) или `.git`-каталог с HEAD; пустой `.git`-каталог
    (мусор в /tmp) репозиторием не считается. Внешний каталог остаётся на выбор владельца;
    права файла/каталога state — в `save_state`/`secure_state_dir` (600/700)."""
    try:
        q = p.resolve()
    except OSError:
        die("YC_VM_STATE_DIR: путь не разрешается (symlink/права) — проверьте вручную", 2)
    for d in (q, *q.parents):
        g = d / ".git"
        if g.is_file() or (g.is_dir() and (g / "HEAD").exists()):
            die("YC_VM_STATE_DIR внутри рабочей копии git — state (адрес ВМ) не должен попадать в репозиторий", 2)


def state_path(state_dir: Path, aid: str) -> Path:
    return state_dir / f"{aid}.json"


def state_lock(state_dir: Path, aid: str) -> Path:
    """lock-файл полного цикла read/modify/write (flock, см. `locked`)."""
    return state_dir / f".{aid}.lock"


def secure_state_dir(state_dir: Path) -> None:
    """State секретен (публичный адрес ВМ): новый dedicated каталог — сразу 700 (mkdir с mode=0o700
    под текущим umask процесса: umask не меняется — он процесс-глобален и поток общего пользования;
    каталог ни на мгновение не открыт group/other, конкурент не видит промежуточный 755);
    недостающие родители создаются отдельно так же 700 под текущим umask, права существующих
    не трогаются. Существующий каталог — только с нашим владельцем и без доступа group/other.
    Права существующего каталога (HOME и т.п.) **не меняются** — небезопасный отвергается."""
    for p in reversed((state_dir / "_").parents[:-1]):   # от существующего предка вниз, каждый 700
        if not p.is_dir():
            p.mkdir(mode=0o700)
    state_dir.mkdir(mode=0o700, exist_ok=True)
    st = state_dir.stat()
    if not stat.S_ISDIR(st.st_mode):
        die("YC_VM_STATE_DIR: это не каталог", 2)
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
        die("YC_VM_STATE_DIR: существующий каталог небезопасен (владелец/права group/other) — "
            "укажите dedicated каталог 700; права существующего не меняю", 2)


@contextmanager
def locked(state_dir: Path, aid: str):
    """Блокировка на весь цикл команды: конкурентные create/start/destroy для одного assignment
    выстраиваются в очередь, а не теряют state друг у друга. Каталог — `secure_state_dir` (700)."""
    secure_state_dir(state_dir)
    with open(state_lock(state_dir, aid), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_state(state_dir: Path, aid: str) -> dict | None:
    p = state_path(state_dir, aid)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(state_dir: Path, aid: str, **kv) -> dict:
    """Атомарная запись с 600 **с самого первого файла**: временный файл создаётся через mkstemp с 600
    (umask процесса не делает его world-readable), затем fsync и replace. Ошибка не стирает state.
    Известные vm_id/operation_id сохраняются сразу — state переживает падение процесса между шагами."""
    p = state_path(state_dir, aid)
    st = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    st.update(kv)
    secure_state_dir(state_dir)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=f".{aid}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        os.chmod(p, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return st


def record(state_dir: Path, aid: str, **kv) -> dict:
    """Запись в state перед отказом: ошибка записи не глотается — сообщается отдельной строкой в stderr
    (не теряется), но не подменяет исходный код отказа, который печатается следом."""
    try:
        return save_state(state_dir, aid, **kv)
    except OSError as e:
        print(f"yc-vm: state не записан ({type(e).__name__}) — состояние {aid}.json может отставать", file=sys.stderr, flush=True)
        return load_state(state_dir, aid) or {}


# --- лимит всех ВМ каталога (A4, #6)
def create_limit() -> int:
    """Потолок числа **всех** ВМ каталога: `YC_VM_MAX_INSTANCES`, по умолчанию 3 (конфигурация без правки кода)."""
    raw = (os.environ.get("YC_VM_MAX_INSTANCES") or "").strip()
    if not raw:
        return 3
    if not raw.isdigit() or int(raw) < 1:
        die(f"YC_VM_MAX_INSTANCES: целое >= 1, получено {raw!r}", 2)
    return int(raw)


@contextmanager
def create_locked(state_dir: Path):
    """Общая межпроцессная блокировка **всех** свежих create каталога: проверка лимита и отправка Create
    атомарны относительно create другого assignment — параллельные запуски выстраиваются в очередь,
    а не создают лишнюю ВМ поверх лимита. Отдельный lock-файл (не per-assignment), порядок всегда
    create → assignment (`locked` уже взят) — взаимной блокировки нет."""
    secure_state_dir(state_dir)
    with open(state_dir / ".create.lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --- операции yc
def vm_list(runner, home: Path) -> list[dict]:
    """Все ВМ каталога (профиль задаёт folder-id)."""
    return yc(runner, home, "compute", "instance", "list") or []


def vm_get(runner, home: Path, vm_id: str) -> dict | None:
    try:
        return yc(runner, home, "compute", "instance", "get", "--id", vm_id)
    except YcVmError as e:
        if "NotFound" in str(e):
            return None
        raise


def vm_find(runner, home: Path, aid: str) -> list[dict]:
    """ВМ задания по метке labels.assignment_id (без изменения чего-либо)."""
    return [v for v in vm_list(runner, home) if (v.get("labels") or {}).get("assignment_id") == aid]


def op_wait(runner, home: Path, op_id: str, timeout: float = OP_TIMEOUT) -> dict:
    """Ожидание операции (ограничено; каждый вызов yc — со своим timeout): done → ответ;
    не done к таймауту → YcVmError код 2. Таймаут операции — не провал Create: состояние неопределённое
    (см. cmd_create), запасная зона по нему не выбирается."""
    deadline = time.monotonic() + timeout
    while True:
        op = yc(runner, home, "operation", "get", op_id)
        if op and op.get("done"):
            return op
        if time.monotonic() >= deadline:
            raise YcVmError(f"операция не завершилась за {timeout:.0f} с", 2)
        time.sleep(5)


def op_error(op: dict) -> tuple[str, bool] | None:
    """(текст, ресурс_лимит?) ошибки операции или None. google.rpc.Status отдаёт **числовой** `code`
    (8 = ResourceExhausted); словесный `code_name` встречается не всегда — берём оба."""
    err = op.get("error")
    if not err:
        return None
    num = err.get("code")
    name = err.get("code_name") or (GRPC_NUM.get(num) if isinstance(num, int) else None) or str(num or "?")
    limit = name == "ResourceExhausted"
    return (f"not enough resources (ResourceExhausted)" if limit else f"операция завершилась ошибкой {name}", limit)


def public_ip(vm: dict) -> str | None:
    """Динамический one_to_one_nat IPv4 из первого интерфейса; в вывод не печатается — только в state."""
    for iface in vm.get("network_interfaces") or []:
        nat = iface.get("primary_v4_address", {}).get("one_to_one_nat") or {}
        addr = nat.get("address")
        if addr:
            return addr
    return None


def add_labels(runner, home: Path, vm_id: str, labels: dict) -> None:
    """Дописать метки задания (после усыновления, `add-labels` есть в yc 1.29.0). Метки уже есть — не вызывается."""
    yc(runner, home, "compute", "instance", "add-labels", "--id", vm_id,
       "--labels", ",".join(f"{k}={v}" for k, v in labels.items()))


def net_ids(runner, home: Path, cfg: dict, zone: str) -> dict:
    """Реальные ID подсети зоны и группы `task-vm` единственной сети `default` каталога (ADR-038).
    `security-group-ids` и `subnet-id` в `Instance.Create` принимают только ID, имена не годятся;
    `default-sg` не используется никогда. Нет/неоднозначно — отказ до Create."""
    nets = yc(runner, home, "vpc", "network", "list", "--folder-id", cfg["folder"]) or []
    defaults = [n for n in nets if n.get("name") == "default"]
    if len(nets) != 1 or len(defaults) != 1:
        # любая вторая сеть в каталоге (default или нет) ломает единственность — отказ до Create
        die(f"сетей в каталоге {len(nets)} (default: {len(defaults)}) — ожидалась ровно одна default (ADR-038), Create не выполняю", 2)
    net_id = defaults[0]["id"]
    subs = [s for s in (yc(runner, home, "vpc", "subnet", "list", "--folder-id", cfg["folder"]) or [])
            if s.get("network_id") == net_id and s.get("zone_id") == zone]
    if len(subs) != 1:
        die(f"подсетей зоны {zone} в сети default: {len(subs)} — ожидалась одна, Create не выполняю", 2)
    groups = [g for g in (yc(runner, home, "vpc", "security-group", "list", "--folder-id", cfg["folder"]) or [])
              if g.get("name") == SEC_GROUP and g.get("network_id") == net_id]
    if len(groups) != 1:
        die(f"групп {SEC_GROUP} в сети default: {len(groups)} — ожидалась одна (инфраструктура A2), Create не выполняю", 2)
    return {"subnet": subs[0]["id"], "sg": groups[0]["id"]}


def image_id(runner, home: Path) -> str:
    """ID последнего образа семейства IMAGE_FAMILY (каталог standard-images); передаётся в Create
    как image-id и фиксируется в state — какой образ реально использован, а не только семейство."""
    return yc(runner, home, "compute", "image", "get-latest-from-family", IMAGE_FAMILY,
              "--folder-id", "standard-images")["id"]


def user_data(pubkey: str) -> str:
    """cloud-init без секретов: публичный ssh-ключ ВМ заданий (закрытая часть — на lab-ctl) и
    административные права платформенного пользователя. Явная запись `users:` без `default` не наследует
    sudo образа — без `sudo`/`groups` гость не может выполнить `shutdown` (блок 4 PR #27).
    `lock_passwd` — вход только по ключу; пароль пользователя заблокирован.
    Это административный вход lab-ctl по task key: ключ кандидата и SA в госте по-прежнему нет."""
    return (
        "#cloud-config\n"
        "users:\n"
        f"  - name: {VM_USER}\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "    groups: [sudo]\n"
        "    lock_passwd: true\n"
        "    ssh_authorized_keys:\n"
        f"      - {pubkey}\n"
    )


# --- create
def labels_for_mode(aid: str, deadline: int, mode: str) -> dict:
    """Метки в самом Create: legacy A3/A4 — срок **удаления** `vm_deadline`; review-retained — конец
    работы кандидата `candidate_deadline`, контрактная метка lifecycle и начальная фаза `active`."""
    if mode == MODE_REVIEW:
        return {"lab": LABEL_LAB, "assignment_id": aid, LIFECYCLE_LABEL: MODE_REVIEW,
                "phase": PHASE_ACTIVE, CANDIDATE_DEADLINE_LABEL: str(deadline)}
    return {"lab": LABEL_LAB, "assignment_id": aid, "vm_deadline": str(deadline)}


def vm_mode(vm: dict, st: dict) -> str:
    """Режим ВМ: метка облака — истина для reaper; state — только когда метки еще нет."""
    label = (vm.get("labels") or {}).get(LIFECYCLE_LABEL) or st.get("lifecycle")
    return MODE_REVIEW if label == MODE_REVIEW else MODE_LEGACY


def vm_phase(vm: dict, st: dict) -> str | None:
    return (vm.get("labels") or {}).get("phase") or st.get("phase")


def candidate_deadline_of(vm: dict, st: dict) -> int | None:
    """Конец работы кандидата (review-retained): неразборчиво/нет — None (безопасного действия нет)."""
    for v in ((vm.get("labels") or {}).get(CANDIDATE_DEADLINE_LABEL), st.get(CANDIDATE_DEADLINE_LABEL)):
        if v is not None and str(v).strip().isdigit() and int(v) > 0:
            return int(v)
    return None


def lifecycle_state(mode: str, deadline: int, phase: str | None = None) -> dict:
    """Поля state, дополняющие облачные метки: review-retained — срок сдачи и фаза, legacy — vm_deadline."""
    if mode == MODE_REVIEW:
        out = {"lifecycle": MODE_REVIEW, CANDIDATE_DEADLINE_LABEL: deadline, "phase": phase or PHASE_ACTIVE}
        return out
    return {"lifecycle": MODE_LEGACY, "vm_deadline": deadline}


def create_request(runner, home: Path, cfg: dict, aid: str, deadline: int, zone: str, name: str,
                   pubkey: str, state_dir: Path, mode: str = MODE_LEGACY) -> dict:
    """Словарь {vm_id, operation_id, image_id, zone, name}. `name`/`labels` — в самом Create (ADR-035).
    Операция отправлена: все известные идентификаторы (vm_id и/или operation_id) — **одним** сохранением
    в state до проверки полноты ответа (без промежуточного сохранения только operation_id); неполный
    или пустой/не-объект ответ → unknown, повторного Create нет."""
    img = image_id(runner, home)
    ids = net_ids(runner, home, cfg, zone)
    # многострочный cloud-init передаётся файлом (mode 600, tempfile.MKSTemp): `--metadata user-data=<text>`
    # обрезается yc-парсером по первой newline (PR #25) — гость получал empty cloud config без ssh-ключей
    fd, ud_path = tempfile.mkstemp(prefix="a3-user-data-", suffix=".yml")
    ud_file = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as ud_file:
            ud_file.write(user_data(pubkey))
        os.chmod(ud_path, 0o600)   # до запуска подпроцесса: ключ ВМ заданий из файла рядом со скриптом
        op = yc(runner, home, "compute", "instance", "create", name,
                "--folder-id", cfg["folder"],
                "--zone", zone,
                "--platform", PLATFORM,
                "--cores", str(CORES), "--core-fraction", str(CORE_FRACTION), "--memory", str(MEMORY),
                "--preemptible",
                "--create-boot-disk", f"type=network-ssd,size={DISK_GB},image-id={img},auto-delete=true",
                "--network-interface", f"subnet-id={ids['subnet']},security-group-ids={ids['sg']},nat-ip-version=ipv4",
                "--metadata-from-file", f"user-data={ud_path}",
                "--metadata-options", ",".join(f"{k}={v}" for k, v in MO_OPTS.items()),
                "--labels", ",".join(f"{k}={v}" for k, v in labels_for_mode(aid, deadline, mode).items()),
                "--async")
    finally:
        # файл ключей удалён сразу после вызова yc (успех/ошибка/таймаут): путь существует в /tmp только во время create
        if ud_file is not None and not ud_file.closed:
            ud_file.close()
        try:
            os.unlink(ud_path)
        except FileNotFoundError:
            pass
    # пустой/повреждённый/не-объект ответ — идентификаторов нет: сохраняется известное, исход unknown
    resp = op if isinstance(op, dict) else {}
    md = resp.get("metadata")
    op_id = resp.get("id")
    vm_id = md.get("instance_id") if isinstance(md, dict) else None
    # все известные идентификаторы — одним сохранением ДО проверки полноты: полный ответ пишет
    # vm_id+operation_id сразу, ответ только с vm_id (или только operation_id) — тоже не теряет его
    known = {"image_id": img, "zone": zone, "name": name}
    if op_id:
        known["operation_id"] = op_id
    if vm_id:
        known["vm_id"] = vm_id
    save_state(state_dir, aid, **known)
    if not op_id or not vm_id:
        # Create отправлен, ответ неполный/повреждён: ВМ может существовать — только unknown, без повторного запроса
        raise YcVmError("Create отправлен, в ответе нет operation_id/instance_id — ручная сверка", 3)
    return {"image_id": img, "operation_id": op_id, "vm_id": vm_id, "zone": zone, "name": name}


def wait_ready(runner, home: Path, state_dir: Path, aid: str, vm_id: str) -> None:
    """RUNNING + адрес → ready. Таймаут — состояние неопределённое (unknown), не failed."""
    deadline = time.monotonic() + READY_TIMEOUT
    while True:
        vm = vm_get(runner, home, vm_id) or {}
        ip = public_ip(vm)
        if vm.get("status") == "RUNNING" and ip:
            save_state(state_dir, aid, status="ready", public_ip=ip, created_at=vm.get("created_at"), last_error=None)
            z = (load_state(state_dir, aid) or {}).get("zone") or "?"
            print(f"{aid}: ВМ готова (зона {z})")
            return
        if time.monotonic() >= deadline:
            record(state_dir, aid, status="unknown", last_error=f"ВМ не стала RUNNING за {READY_TIMEOUT:.0f} с")
            die(f"{aid}: ВМ не стала RUNNING за {READY_TIMEOUT:.0f} с (статус {vm.get('status')}) — unknown, ручная сверка", 3)
        time.sleep(5)


def cmd_create(runner, home: Path, cfg: dict, state_dir: Path, aid: str, deadline: int, zone: str,
               mode: str = MODE_LEGACY) -> int:
    if zone not in ZONES:
        die(f"зона {zone} не из существующих подсетей default ({', '.join(ZONES)})", 2)
    if time.time() >= deadline:
        what = "candidate_deadline (конец работы кандидата)" if mode == MODE_REVIEW else "vm_deadline"
        die(f"{aid}: {what} {deadline} уже истёк — Create не выполняю", 1)
    name = f"task-{aid}"
    pubkey_path = Path(os.environ.get("TASK_VM_SSH_PUBKEY") or HERE / SSH_PUBKEY_FILE)
    if not pubkey_path.is_file():
        die("нет публичного ssh-ключа ВМ заданий (TASK_VM_SSH_PUBKEY или файл рядом со скриптом) — облако не трогаю", 2)
    pubkey = pubkey_path.read_text(encoding="utf-8").strip()
    if not pubkey or len(pubkey.split()) < 2:
        die("TASK_VM_SSH_PUBKEY: файл не похож на публичный ключ", 2)

    st = load_state(state_dir, aid) or {}
    if st.get("status") == "destroyed":
        die(f"{aid}: уже destroyed — создайте задание заново", 1)
    if st.get("lifecycle") and st["lifecycle"] != mode:
        die(f"{aid}: state уже ведётся в режиме {st['lifecycle']} — режим жизненного цикла не меняю", 1)
    # перед запросом — поиск ВМ с меткой assignment_id: найдена → усыновить, новой не создавать
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        record(state_dir, aid, status="unknown", last_error="ВМ с меткой assignment_id больше одной — ручная сверка")
        die(f"{aid}: ВМ с меткой assignment_id больше одной — ручная сверка, ничего не делаю", 3)
    if found:
        vm = found[0]
        labels = vm.get("labels") or {}
        if labels.get("lab") != LABEL_LAB:
            # чужая ВМ: метка assignment_id совпала, но она не наша — не усыновляем, метки не перезаписываем
            record(state_dir, aid, status="unknown",
                   last_error="ВМ с меткой assignment_id без lab=assignment — чужая, ручная сверка")
            die(f"{aid}: ВМ с меткой assignment_id, но без lab={LABEL_LAB} — чужая, не усыновляю и метки не пишу", 3)
        if vm.get("folder_id") != cfg["folder"]:
            # GET list ограничен профилем, но при расширении прав SA ВМ того же имени/меток может лежать в другом каталоге
            record(state_dir, aid, status="unknown",
                   last_error="ВМ с меткой assignment_id в другом каталоге — ручная сверка")
            die(f"{aid}: ВМ с меткой assignment_id в другом каталоге — не усыновляю и метки не пишу", 3)
        if vm_mode(vm, st) != mode:
            # ВМ другого жизненного цикла не переводится: legacy A3/A4 и review-retained несовместимы
            record(state_dir, aid, status="unknown",
                   last_error="ВМ с меткой assignment_id создана в другом режиме жизненного цикла")
            die(f"{aid}: ВМ с меткой assignment_id создана в другом режиме жизненного цикла — ручная сверка", 3)
        phase = vm_phase(vm, st)
        if mode == MODE_REVIEW and phase not in (None, PHASE_ACTIVE):
            # сданную/проверяемую ВМ повторный create не оживляет и candidate-доступ не возвращает
            die(f"{aid}: ВМ в фазе {phase} — create не возвращает доступ кандидата (сверка: review-start/destroy)", 1)
        if st.get("status") == "ready":
            print(f"{aid}: уже ready — без действий")
            return 0
        # усыновление: дописываем только НЕДОСТАЮЩИЕ метки; существующий срок ВМ не продлевается
        # аргументом create (значение уже есть — не перезаписываем), фаза остаётся как в облаке
        if mode == MODE_REVIEW:
            effective_dl = candidate_deadline_of(vm, st) or deadline
        else:
            effective_dl = vm_deadline_of(vm, st, deadline)
        need = {k: v for k, v in labels_for_mode(aid, effective_dl, mode).items()
                if k != "phase" and labels.get(k) != v}
        save_state(state_dir, aid, vm_id=vm["id"], name=vm.get("name") or name, zone=vm.get("zone_id") or zone,
                   created_at=vm.get("created_at"), status="creating", public_ip=public_ip(vm),
                   **lifecycle_state(mode, effective_dl, phase))
        if need:
            add_labels(runner, home, vm["id"], need)
        print(f"{aid}: усыновлена существующая ВМ")
        wait_ready(runner, home, state_dir, aid, vm["id"])
        return 0
    # ВМ по метке нет
    if st.get("vm_id") or st.get("status") in ("creating", "failed", "unknown"):
        # создавали, но по метке не найдено: ответ мог потеряться после отправки Create (ВМ без метки не бывает —
        # метки атомарны). Повторный Create **запрещён**: возможен дубль. Ручная сверка.
        record(state_dir, aid, status="unknown",
               last_error="Create уже отправлялся, ВМ по метке не найдена — ручная сверка (повторный Create запрещён)")
        die(f"{aid}: Create уже отправлялся, ВМ по метке не найдена — unknown, повторный Create запрещён", 3)

    # свежий Create — только под общей блокировкой create: проверка лимита и отправка атомарны (A4)
    with create_locked(state_dir):
        return create_fresh(runner, home, cfg, state_dir, aid, deadline, zone, name, pubkey, mode)


def create_fresh(runner, home: Path, cfg: dict, state_dir: Path, aid: str, deadline: int, zone: str,
                 name: str, pubkey: str, mode: str = MODE_LEGACY) -> int:
    """Свежий Create; вызывается под `create_locked` — лимит всех ВМ каталога проверяется здесь.
    Основная зона, при доказанном not enough resources — одна попытка в запасной."""
    limit = create_limit()
    n = len(vm_list(runner, home))          # считаются все ВМ каталога, не только задания (A4)
    if n >= limit:
        die(f"{aid}: ВМ в каталоге {n} при лимите {limit} — Create отклонён "
            f"(усыновление существующей своей ВМ и destroy возможны)", 1)
    for z in ((zone, ZONE_SPARE) if zone != ZONE_SPARE else (zone,)):
        save_state(state_dir, aid, status="creating", zone=z, name=name,
                   **lifecycle_state(mode, deadline))
        try:
            kv = create_request(runner, home, cfg, aid, deadline, z, name, pubkey, state_dir, mode)
        except YcVmError as e:
            if "ResourceExhausted" in str(e):
                # доказанный отказ без ВМ (запрос отвергнут) — запасная зона допустима (п. 2 контракта)
                if z != ZONE_SPARE and zone != ZONE_SPARE:
                    print(f"{aid}: not enough resources в зоне {z} — попытка в запасной {ZONE_SPARE}", flush=True)
                    continue
                record(state_dir, aid, status="failed", last_error=str(e))
                die(f"{aid}: {e} — ВМ не создана (обе зоны)", 1)
            # не дождались ответа (timeout/не-JSON/вылет CLI) — Create мог уйти: unknown, не failed
            record(state_dir, aid, status="unknown", last_error=str(e))
            die(f"{aid}: {e} — Create отправлен, ответ не получен; unknown, ручная сверка", 3)
        # vm_id и operation_id уже сохранены одним сохранением в create_request — до ожидания операции
        op_id = kv["operation_id"]
        vm_id = kv["vm_id"]
        try:
            op = op_wait(runner, home, op_id)
        except YcVmError as e:
            record(state_dir, aid, status="unknown", last_error=str(e))
            die(f"{aid}: {e} — неизвестно, создана ли ВМ; ручная сверка (Create не повторается)", 3)
        err = op_error(op)
        if err:
            msg, limit = err
            vm = vm_get(runner, home, vm_id) or None
            if vm:
                record(state_dir, aid, vm_id=vm_id, status="unknown",
                       last_error=f"{msg} — ВМ существует в состоянии {vm.get('status')}, ручная сверка")
                die(f"{aid}: {msg} — ВМ в состоянии {vm.get('status')}, повторный Create запрещён (unknown)", 3)
            if limit and z != ZONE_SPARE and zone != ZONE_SPARE:
                print(f"{aid}: not enough resources в зоне {z} — попытка в запасной {ZONE_SPARE}", flush=True)
                continue
            record(state_dir, aid, status="failed", last_error=msg)
            die(f"{aid}: {msg} — ВМ не создана" + (" (обе зоны)" if z == ZONE_SPARE else ""), 1)
        wait_ready(runner, home, state_dir, aid, vm_id)
        return 0
    return 1   # недостижимо: цикл всегда завершается die/return


def vm_deadline_of(vm: dict, st: dict, default: int) -> int:
    """Существующий vm_deadline ВМ/state при усыновлении; 0 — нет нигде (тогда аргумент create)."""
    for v in ((vm.get("labels") or {}).get("vm_deadline"), st.get("vm_deadline")):
        if v is not None and str(v).isdigit() and int(v) > 0:
            return int(v)
    return default


# --- start / destroy / status / list
def vm_of_aid(runner, home: Path, cfg: dict, st: dict, aid: str, for_change: bool) -> dict | None:
    """ВМ задания для изменения: по метке; если по метке нет — по сохранённому vm_id (GET может вернуть ВМ
    другого каталога при расширении прав SA — поэтому проверяется folder_id). Любая найденная ВМ обязана
    быть нашей: `lab=assignment` **и** `assignment_id=<aid>` **и** наш каталог, иначе — отказ (чужую не трогаем)."""
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        return None
    vm = found[0] if found else ((vm_get(runner, home, st["vm_id"])) if st.get("vm_id") else None)
    if vm is None:
        return None
    labels = vm.get("labels") or {}
    if labels.get("lab") != LABEL_LAB or labels.get("assignment_id") != aid:
        if for_change:
            die(f"{aid}: ВМ найдена, но метки не наши (lab/assignment_id) — чужая, не трогаю", 1)
        return None
    if vm.get("folder_id") != cfg["folder"]:
        # метки наши, но ВМ в другом каталоге: не наша — не меняем (SA мог получить права шире профиля)
        if for_change:
            die(f"{aid}: ВМ найдена с нашими метками, но в другом каталоге — не трогаю", 1)
        return None
    return vm


def more_than_one(runner, home: Path, aid: str, state_dir: Path, what: str) -> None:
    if len(vm_find(runner, home, aid)) > 1:
        record(state_dir, aid, status="unknown", last_error="ВМ с меткой больше одной — ручная сверка")
        die(f"{aid}: ВМ с меткой assignment_id больше одной — ручная сверка, {what}", 3)


def cmd_start(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid) or {}
    if st.get("status") == "destroyed":
        die(f"{aid}: ВМ уничтожена — start не имеет смысла", 1)
    more_than_one(runner, home, aid, state_dir, "start не запускаю")
    vm = vm_of_aid(runner, home, cfg, st, aid, for_change=True)
    if not vm:
        record(state_dir, aid, status="unknown", last_error="ВМ не найдена — ручная сверка")
        die(f"{aid}: ВМ не найдена (state={'есть' if st else 'нет'}) — unknown, ручная сверка", 3)
    vm_id = vm["id"]
    mode = vm_mode(vm, st)
    if mode == MODE_REVIEW:
        # review-retained: старт — только по явной операторской команде review-start, не возвращая candidate-доступ
        phase = vm_phase(vm, st)
        if phase != PHASE_ACTIVE:
            die(f"{aid}: фаза {phase or '?'} — start не запускает среду проверки; используйте review-start", 1)
        deadline = candidate_deadline_of(vm, st)
        if deadline is None:
            record(state_dir, aid, status="unknown", last_error="candidate_deadline неразборчив в review-retained")
            die(f"{aid}: candidate_deadline неразборчив — start не выполняю, ручная сверка", 3)
    else:
        deadline = vm_deadline_of(vm, st, 0)
    save_state(state_dir, aid, vm_id=vm_id, zone=vm.get("zone_id"))
    if deadline and time.time() >= deadline:
        what = "candidate_deadline" if mode == MODE_REVIEW else "vm_deadline"
        die(f"{aid}: {what} истёк — ВМ просрочена, start не запускаю", 1)
    status = vm.get("status")
    if status == "RUNNING":
        save_state(state_dir, aid, status="ready", public_ip=public_ip(vm), last_error=None)
        print(f"{aid}: уже RUNNING — адрес перечитан")
        return 0
    if status != "STOPPED":
        die(f"{aid}: ВМ в состоянии {status} — start только для STOPPED", 1)
    try:
        op = yc(runner, home, "compute", "instance", "start", "--id", vm_id, "--async")
    except YcVmError as e:
        if "ResourceExhausted" in str(e) or "not enough resources" in str(e):
            record(state_dir, aid, status="stopped", last_error=str(e))
            die(f"{aid}: {e} — ВМ остановлена, повторит reaper", 1)
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — start не выполнен, состояние неизвестно", 3)
    op = op if isinstance(op, dict) else {}   # пустой/не-объект ответ — безопасный отказ без трейсбека
    op_id = op.get("id")
    if not op_id:
        # ответ пуст/повреждён, операция могла уйти: unknown (известный vm_id уже сохранён)
        record(state_dir, aid, status="unknown", last_error="start: в ответе нет operation_id")
        die(f"{aid}: start: в ответе операции нет id — состояние неизвестно, ручная сверка", 3)
    save_state(state_dir, aid, operation_id=op_id, status="starting")
    try:
        op = op_wait(runner, home, op_id)
    except YcVmError as e:
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — неизвестно, запустилась ли ВМ; ручная сверка", 3)
    err = op_error(op)                    # завершившаяся операция может содержать error (google.rpc.Status)
    if err:
        msg, limit = err
        # start-операция завершилась ошибкой: ВМ осталась STOPPED (переход не состоялся).
        # Ресурс-лимит — категория API, а не ошибка вызова CLI: сохраняем stopped/категорию, код 1.
        if limit:
            record(state_dir, aid, status="stopped", last_error=msg)
            die(f"{aid}: {msg} — ВМ остановлена, повторит reaper", 1)
        record(state_dir, aid, status="stopped", last_error=msg)
        die(f"{aid}: {msg} — ВМ не запущена", 2)
    vm = vm_get(runner, home, vm_id) or {}
    ip = public_ip(vm)
    if vm.get("status") == "RUNNING" and ip:
        save_state(state_dir, aid, status="ready", public_ip=ip, last_error=None)
        print(f"{aid}: ВМ запущена, адрес перечитан (зона {vm.get('zone_id')})")
        return 0
    record(state_dir, aid, status="stopped", last_error=f"start: статус {vm.get('status')}")
    die(f"{aid}: start: ВМ в состоянии {vm.get('status')}", 2)


def managed_vm(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> tuple[dict, dict, str]:
    """Наша review-retained ВМ под ownership-проверкой: (state, vm, phase). Иначе — отказ без мутаций."""
    st = load_state(state_dir, aid) or {}
    if not st:
        die(f"{aid}: state нет — сначала create в режиме {MODE_REVIEW}", 1)
    more_than_one(runner, home, aid, state_dir, "ничего не меняю")
    vm = vm_of_aid(runner, home, cfg, st, aid, for_change=True)
    if vm is None:
        record(state_dir, aid, status="unknown", last_error="ВМ не найдена — ручная сверка")
        die(f"{aid}: ВМ не найдена — unknown, ручная сверка", 3)
    if vm_mode(vm, st) != MODE_REVIEW:
        die(f"{aid}: ВМ создана без lifecycle={MODE_REVIEW} — операция только для managed режима Lab", 1)
    return st, vm, vm_phase(vm, st)


def stop_vm(runner, home: Path, state_dir: Path, aid: str, vm_id: str) -> None:
    """Штатный cloud stop (не docker stop): диски сохраняются; неизвестный исход — unknown, без повтора Create."""
    try:
        op = yc(runner, home, "compute", "instance", "stop", "--id", vm_id, "--async")
    except YcVmError as e:
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — stop не выполнен, состояние неизвестно", 3)
    op = op if isinstance(op, dict) else {}
    op_id = op.get("id")
    if not op_id:
        record(state_dir, aid, status="unknown", last_error="stop: в ответе нет operation_id")
        die(f"{aid}: stop: в ответе операции нет id — состояние неизвестно, ручная сверка", 3)
    save_state(state_dir, aid, operation_id=op_id)
    try:
        op = op_wait(runner, home, op_id)
    except YcVmError as e:
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — неизвестно, остановлена ли ВМ; ручная сверка", 3)
    err = op_error(op)
    if err:
        record(state_dir, aid, status="unknown", last_error=err[0])
        die(f"{aid}: {err[0]} — stop не подтверждён, ручная сверка", 2)
    if (vm_get(runner, home, vm_id) or {}).get("status") != "STOPPED":
        record(state_dir, aid, status="unknown", last_error="stop: ВМ не перешла в STOPPED")
        die(f"{aid}: stop: ВМ не перешла в STOPPED — ручная сверка", 2)


def start_vm(runner, home: Path, state_dir: Path, aid: str, vm_id: str) -> str:
    """Запуск review-среды: RUNNING + адрес в state; используется только review-start."""
    try:
        op = yc(runner, home, "compute", "instance", "start", "--id", vm_id, "--async")
    except YcVmError as e:
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — start не выполнен, состояние неизвестно", 3)
    op = op if isinstance(op, dict) else {}
    op_id = op.get("id")
    if not op_id:
        record(state_dir, aid, status="unknown", last_error="start: в ответе нет operation_id")
        die(f"{aid}: start: в ответе операции нет id — состояние неизвестно, ручная сверка", 3)
    save_state(state_dir, aid, operation_id=op_id)
    try:
        op = op_wait(runner, home, op_id)
    except YcVmError as e:
        record(state_dir, aid, status="unknown", last_error=str(e))
        die(f"{aid}: {e} — неизвестно, запустилась ли ВМ; ручная сверка", 3)
    err = op_error(op)
    if err:
        record(state_dir, aid, status="unknown", last_error=err[0])
        die(f"{aid}: {err[0]} — ВМ не запущена", 2)
    vm = vm_get(runner, home, vm_id) or {}
    ip = public_ip(vm)
    if vm.get("status") != "RUNNING" or not ip:
        record(state_dir, aid, status="unknown", last_error=f"start: статус {vm.get('status')}")
        die(f"{aid}: start: ВМ в состоянии {vm.get('status')}", 2)
    return ip


def cmd_finish(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    """Закрыть сдачу review-retained: фаза awaiting_review (сначала метка, потом stop) → ВМ STOPPED,
    диски сохранены. Повтор безопасен: awaiting_review + RUNNING допроводит stop, + STOPPED — без действий.
    Фаза review_running/destroying/неизвестная — отказ (проверка/удаление не прерываются молча)."""
    st, vm, phase = managed_vm(runner, home, cfg, state_dir, aid)
    vm_id = vm["id"]
    if phase == PHASE_ACTIVE:
        # метка фазы — ДО остановки: reaper не перезапустит сданную ВМ даже если stop ниже не удался
        add_labels(runner, home, vm_id, {"phase": PHASE_AWAITING})
        save_state(state_dir, aid, phase=PHASE_AWAITING)
    elif phase not in (PHASE_AWAITING,):
        die(f"{aid}: фаза {phase or '?'} — finish недопустим (review-start/destroy — отдельные команды)",
            1 if phase in REVIEW_PHASES else 3)
    status = (vm_get(runner, home, vm_id) or {}).get("status")
    if status == "RUNNING":
        stop_vm(runner, home, state_dir, aid, vm_id)
    elif status != "STOPPED":
        record(state_dir, aid, status="unknown", last_error=f"finish: ВМ в состоянии {status}")
        die(f"{aid}: finish: ВМ в состоянии {status} — сдача не подтверждена", 2)
    save_state(state_dir, aid, phase=PHASE_AWAITING, status="stopped", public_ip=None, finished_at=int(time.time()))
    print(f"{aid}: сдача закрыта (phase {PHASE_AWAITING}), ВМ STOPPED, диски сохранены")
    return 0


def cmd_review_start(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    """Запуск среды проверки после сдачи: phase review_running, ВМ RUNNING. Candidate-доступ
    (Gitea/вход/автодеплой) этой командой не возвращается — не входит в её область."""
    st, vm, phase = managed_vm(runner, home, cfg, state_dir, aid)
    vm_id = vm["id"]
    if phase == PHASE_ACTIVE:
        die(f"{aid}: кандидат ешё работает (phase {PHASE_ACTIVE}) — сначала finish", 1)
    if phase not in (PHASE_AWAITING, PHASE_REVIEW):
        die(f"{aid}: фаза {phase or '?'} — review-start недопустим", 1 if phase in REVIEW_PHASES else 3)
    if phase == PHASE_AWAITING:
        # фаза review_running — ДО start: reaper не трогает/не воскрешает начатую проверку
        add_labels(runner, home, vm_id, {"phase": PHASE_REVIEW})
        save_state(state_dir, aid, phase=PHASE_REVIEW)
    status = (vm_get(runner, home, vm_id) or {}).get("status")
    if status == "RUNNING":
        ip = public_ip(vm_get(runner, home, vm_id) or {})
        if not ip:
            record(state_dir, aid, status="unknown", last_error="review-start: RUNNING без адреса")
            die(f"{aid}: review-start: ВМ RUNNING без адреса — ручная сверка", 2)
    elif status == "STOPPED":
        ip = start_vm(runner, home, state_dir, aid, vm_id)
    else:
        record(state_dir, aid, status="unknown", last_error=f"review-start: ВМ в состоянии {status}")
        die(f"{aid}: review-start: ВМ в состоянии {status}", 2)
    save_state(state_dir, aid, phase=PHASE_REVIEW, status="ready", public_ip=ip, last_error=None)
    print(f"{aid}: среда проверки запущена (phase {PHASE_REVIEW}); доступ проверяющего — только "
          f"операторский, candidate-доступ не возвращается")
    return 0


def cmd_destroy(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid) or {}
    if st.get("status") == "destroyed":
        print(f"{aid}: уже destroyed — без действий")
        return 0
    more_than_one(runner, home, aid, state_dir, "ничего не удаляю")
    vm = vm_of_aid(runner, home, cfg, st, aid, for_change=True)
    managed = st.get("lifecycle") == MODE_REVIEW or (vm is not None and vm_mode(vm, st) == MODE_REVIEW)
    if vm is None:
        if managed and st.get("phase") in (PHASE_ACTIVE,):
            record(state_dir, aid, status="unknown", last_error="review-retained: ВМ нет, фаза active — ручная сверка")
            die(f"{aid}: review-retained: ВМ нет в фазе active — ручная сверка", 3)
        if st.get("vm_id"):
            save_state(state_dir, aid, status="destroyed", public_ip=None, last_error=None,
                       **({"phase": PHASE_DESTROYED} if managed else {}))
            print(f"{aid}: ВМ уже нет — destroyed")
            return 0
        die(f"{aid}: state и ВМ по метке отсутствуют — удалять нечего", 1)
    vm_id = vm["id"]
    if managed:
        phase = vm_phase(vm, st)
        if phase == PHASE_ACTIVE:
            die(f"{aid}: кандидат ешё работает (phase {PHASE_ACTIVE}) — destroy только после finish", 1)
        if phase in (PHASE_AWAITING, PHASE_REVIEW):
            # метка destroying — ДО delete: reaper не воскресит наполовину удалённую среду
            add_labels(runner, home, vm_id, {"phase": PHASE_DESTROYING})
            save_state(state_dir, aid, phase=PHASE_DESTROYING)
        elif phase != PHASE_DESTROYING:
            die(f"{aid}: фаза {phase or '?'} — destroy недопустим", 1 if phase in REVIEW_PHASES else 3)
    save_state(state_dir, aid, vm_id=vm_id, status="destroying")
    try:
        op = yc(runner, home, "compute", "instance", "delete", "--id", vm_id, "--async")
    except YcVmError as e:
        record(state_dir, aid, status="destroying", last_error=str(e))
        die(f"{aid}: {e} — повторите destroy или удалите вручную", 2)
    op = op if isinstance(op, dict) else {}   # пустой/не-объект ответ — безопасный отказ без трейсбека
    op_id = op.get("id")
    if not op_id:
        record(state_dir, aid, status="destroying", last_error="delete: в ответе нет operation_id")
        die(f"{aid}: delete: в ответе операции нет id — повторите destroy", 2)
    save_state(state_dir, aid, operation_id=op_id)
    try:
        op = op_wait(runner, home, op_id)
    except YcVmError as e:
        record(state_dir, aid, status="destroying", last_error=str(e))
        die(f"{aid}: {e} — повторите destroy или удалите вручную", 2)
    err = op_error(op)
    if err:
        # операция delete завершилась отказом: категория ошибки, а не только «ВМ не исчезла»
        msg, _ = err
        record(state_dir, aid, status="destroying", last_error=msg)
        die(f"{aid}: {msg} — повторите destroy или удалите вручную", 2)
    if vm_get(runner, home, vm_id) is not None:
        record(state_dir, aid, status="destroying", last_error="ВМ не исчезла после операции delete")
        die(f"{aid}: ВМ не исчезла после delete — повторите destroy или удалите вручную", 2)
    save_state(state_dir, aid, status="destroyed", public_ip=None, last_error=None,
               **({"phase": PHASE_DESTROYED} if managed else {}))
    print(f"{aid}: удалена (диски auto-delete); candidate-доступ и входы не восстанавливаются")
    return 0


def cmd_status(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid)
    if not st:
        die(f"{aid}: state нет — сначала create", 1)
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        print(f"{aid}: ВМ с меткой assignment_id — {len(found)} (unknown, ручная сверка); провайдер: не определён")
        return 3
    vm = found[0] if found else (vm_get(runner, home, st["vm_id"]) if st.get("vm_id") else None)
    managed = st.get("lifecycle") == MODE_REVIEW or (vm is not None and vm_mode(vm, st) == MODE_REVIEW)
    extra = ""
    if managed:
        # retained/stopped видимо: диски сохранёны, автоудаления по сроку нет
        extra = f", lifecycle={MODE_REVIEW}, phase={vm_phase(vm, st) if vm else st.get('phase') or '?'}, диски сохранены"
    print(f"{aid}: state={st.get('status')}, провайдер={vm.get('status') if vm else 'нет'}{extra}"
          f"{' (destroyed, GET → 404)' if not vm and st.get('status') == 'destroyed' else ''}")
    return 0


def cmd_list(runner, home: Path, cfg: dict) -> int:
    now = time.time()
    rows = 0
    for v in sorted(vm_list(runner, home), key=lambda x: str(x.get("name"))):
        labels = v.get("labels") or {}
        lab = labels.get("lab")
        aid = labels.get("assignment_id")
        dl = labels.get("vm_deadline")
        left = ""
        if dl and str(dl).isdigit():
            left = f", до vm_deadline {int(dl) - int(now)} с" if int(dl) > now else ", ПРОСРОЧЕНА"
        if labels.get(LIFECYCLE_LABEL) == MODE_REVIEW:
            cd = labels.get(CANDIDATE_DEADLINE_LABEL)
            left = ""
            if cd and str(cd).isdigit():
                left = (f", candidate_deadline {int(cd) - int(now)} с" if int(cd) > now
                        else ", candidate_deadline истёк, ВМ сохраняется")
            left += f", lifecycle={MODE_REVIEW}, phase={labels.get('phase') or '?'} (решение reaper — по фазе)"
        print(f"ВМ {v.get('name')}: {v.get('status')}, labels.lab={lab or '—'}"
              f"{', assignment_id=' + aid if aid else ''}{left}")
        rows += 1
    if not rows:
        print("ВМ каталога: нет")
    return 0


# --- аргументы
def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="yc_vm.py", description="lifecycle ВМ заданий Sandbox (yc)")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="заказать ВМ задания")
    c.add_argument("assignment_id")
    c.add_argument("vm_deadline", help="unix-время (UTC): legacy — удаление ВМ, review-retained — конец работы")
    c.add_argument("--zone", default=ZONE_DEFAULT, choices=ZONES, help=f"зона (по умолчанию {ZONE_DEFAULT})")
    c.add_argument("--mode", default=MODE_LEGACY, choices=(MODE_LEGACY, MODE_REVIEW),
                   help=f"жизненный цикл: {MODE_LEGACY} (A3/A4 по умолчанию) или {MODE_REVIEW} (#42)")
    for cmd in ("status", "start", "finish", "review-start", "destroy"):
        c = sub.add_parser(cmd, help=f"{cmd} ВМ задания")
        c.add_argument("assignment_id")
    sub.add_parser("list", help="все ВМ каталога с метками (reaper A4)")
    return p.parse_args(argv)        # ошибка аргументов/--help: argparse сам завершает (0 для --help, 2 для ошибки)


# имя ВМ task-<aid>: [a-z0-9] и дефис, не длиннее 63, начинается с буквы (t-префикс) и кончается буквой/цифрой.
# с префиксом task-: aid без точки/подчёркивания, первый символ [a-z0-9] (после t-), последний [a-z0-9],
# длина aid 1–57 (task- + 57 = 63)
AID_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,55}[a-z0-9])?")


def check_aid(aid: str) -> None:
    if aid and not AID_RE.fullmatch(aid):
        die("assignment_id: 1–57 символов [a-z0-9-], начинается и кончается буквой/цифрой"
            " (имя ВМ task-<aid> в YC — до 63 символов, lowercase; точка и подчёркивание не допускаются)", 2)


def main(argv: list[str]) -> int:
    args = parse_args(argv[1:])               # разбор/справка — до inventory и yc: --help работает без ключей
    aid = getattr(args, "assignment_id", "")
    check_aid(aid)
    if args.cmd == "create" and not re.fullmatch(r"\d{9,12}", args.vm_deadline):
        die("create: срок — unix-время (UTC): legacy — удаление ВМ, review-retained — конец работы кандидата", 2)
    inv_path = Path(os.environ.get("NERAL_SANBOX_INVENTORY")
                    or (HERE.parent.parent.parent / "devops" / "servers" / "neral-sanbox" / "inventory.env"))
    if not inv_path.is_file():
        die("нет inventory.env (NERAL_SANBOX_INVENTORY) — см. devops/servers/neral-sanbox/inventory.env.example", 2)
    state_dir = Path(os.environ.get("YC_VM_STATE_DIR") or os.path.expanduser("~/.local/state/neral-yc-vm"))
    check_state_dir(state_dir)
    try:
        inv = load_inventory(inv_path)
    except OSError as e:
        die(f"inventory.env не читается ({type(e).__name__})", 2)
    cfg = check_inv(inv)
    try:
        with yc_session(cfg) as home:
            check_folder(run, home, cfg)          # каталог = neral-sanbox, до любых обращений к ВМ
            with locked(state_dir, aid):
                if args.cmd == "create":
                    return cmd_create(run, home, cfg, state_dir, aid, int(args.vm_deadline), args.zone, args.mode)
                if args.cmd == "status":
                    return cmd_status(run, home, cfg, state_dir, aid)
                if args.cmd == "start":
                    return cmd_start(run, home, cfg, state_dir, aid)
                if args.cmd == "finish":
                    return cmd_finish(run, home, cfg, state_dir, aid)
                if args.cmd == "review-start":
                    return cmd_review_start(run, home, cfg, state_dir, aid)
                if args.cmd == "destroy":
                    return cmd_destroy(run, home, cfg, state_dir, aid)
                return cmd_list(run, home, cfg)
    except YcVmError as e:
        die(str(e), e.code)
    except json.JSONDecodeError:
        die("state повреждён (не-JSON) — ручная сверка", 3)
    except OSError as e:
        die(f"ошибка окружения ({type(e).__name__}): yc не запускается, ключ/state недоступны", 2)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
