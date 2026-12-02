"""Lifecycle ВМ заданий Sandbox в каталоге `neral-sanbox` Яндекс Облака: create/status/start/destroy/list.

Минимальный клиент по мотивам `e2e/stand/a2/a2.py` (A3, #5): stdlib + `yc` CLI 1.29.0 с `--format json`
(REST поверх IAM-токена потребовал бы выдачу токена из ключа SA — лишний код с криптографией и временем
жизни; yc CLI уже делает это сам). Не сервис и не универсальный провайдер: только ВМ заданий BI Lab.

Атомарность `name`/`labels` в YC `Instance.Create` (ADR-035): имя `task-<assignment_id>` и метки
`lab=assignment`, `assignment_id`, `vm_deadline` передаются **в самом создании** (в отличие от A2, где имя
ставится PATCH после POST). Метка `assignment_id` видна в `instance list` сразу после ответа — по ней
усыновляется потерянный Create. Диски: загрузочный network-ssd 40 ГБ из образа `ubuntu-2204-lts` (семейство
публичного каталога standard-images), `auto-delete=true` — при удалении ВМ диски уходят вместе с ней.

Безопасность: SA-токен в изолированном `HOME` на время команды (как `devops/servers/neral-sanbox/infra.py`),
конфиг владельца не читается и не меняется, временный каталог удаляется в finally. Публичный адрес ВМ —
только в state (600, вне git), в вывод/логи не попадает: там только assignment_id, имя ВМ, зоны, статусы и
категория ошибки (без сырого stderr `yc`). Известные ID — тоже только в state.

Команды (`python3 -I yc_vm.py <команда> …`; env: `NERAL_SANBOX_INVENTORY` → inventory.env с
YC_SA_KEY_FILE/YC_FOLDER_ID/YC_CLOUD_ID, `YC_VM_STATE_DIR` — каталог state вне git):
  create <assignment_id> <vm_deadline> [--zone ru-central1-a]   заказать ВМ (имя task-<id>); метки, preemptible,
                                                                 2 vCPU/8 ГБ, task-vm, NAT IPv4, metadata без токенов
  status <assignment_id>   статус ВМ (API + state), без изменений и без адреса
  start <assignment_id>    включить STOPPED (до vm_deadline), перечитать адрес
  destroy <assignment_id>  удалить ВМ по vm_id (или по метке), дождаться 404
  list                     все ВМ каталога с метками и остатком до vm_deadline (reaper A4)
  find <assignment_id>     найти ВМ по метке assignment_id: сохранить vm_id в state

Коды выхода: 0 — успех; 1 — отказ без побочных эффектов; 2 — ошибка с остатками; 3 — `unknown`,
ручная сверки (повторное создание запрещено). Ошибка не стирает state.
"""

import importlib.util as _ilu
import json
import os
import re
import shutil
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
IMAGE_FAMILY = "ubuntu-2204-lts"        # семейство публичного каталога standard-images; фактический image_id — в state
VM_USER = "ubuntu"
SSH_PUBKEY_FILE = "task_vm_id_ed25519.pub"   # публичный ключ ВМ заданий, рядом со скриптом (или TASK_VM_SSH_PUBKEY)
LABEL_LAB = "assignment"                # labels: lab=assignment, assignment_id=<id>, vm_deadline=<unix>
SEC_GROUP = "task-vm"
FOLDER_MUST = "neral-sanbox"            # каталог — только этот (п. 8 контракта)
ZONE_DEFAULT, ZONE_SPARE = "ru-central1-a", "ru-central1-d"
ZONES = ("ru-central1-a", "ru-central1-d", "ru-central1-e", "ru-central1-f")   # зоны реальных подсетей default (ADR-038)
MO_OPTS = {"gce-http-token": "disabled", "aws-v1-http-token": "disabled", "aws-v2-http-token": "disabled",
           "gce-http-endpoint": "enabled"}   # *HttpToken=DISABLED: metadata не отдаёт токены SA (ADR-037)

GRPC_CODES = frozenset(("Cancelled", "Unknown", "InvalidArgument", "DeadlineExceeded", "NotFound", "AlreadyExists",
                        "PermissionDenied", "ResourceExhausted", "FailedPrecondition", "Aborted", "OutOfRange",
                        "Unimplemented", "Internal", "Unavailable", "DataLoss", "Unauthenticated"))


class YcVmError(Exception):
    """Ошибка клиента: `code` — код выхода (1/2/3), сообщение — без сырого stderr и данных окружения."""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


def die(msg: str, code: int = 2) -> None:
    print(f"yc-vm: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# --- изолированная сессия yc (как devops/servers/neral-sanbox/infra.py, без импорта его кода)
def run(cmd: list[str], home: Path) -> str:
    """Запуск `yc` с HOME=временный каталог: конфиг — <home>/.config/yandex-cloud/, конфиг владельца не трогается.
    Не 0 — исключение YcVmError: команда, код выхода, код gRPC — без сырого stderr (в нём бывают ID, пути, адреса)."""
    env = dict(os.environ, HOME=str(home), YC_CONFIG_PATH=str(home / "config.yaml"))  # YC_CONFIG_PATH — про запас
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if p.returncode != 0:
        raise YcVmError(cli_error(cmd, p.returncode, p.stderr, p.stdout))
    return p.stdout


def spawn(cmd: list[str], env: dict) -> tuple[int, str, str]:
    """Процесс yc → (код, stdout, stderr). Отделён от run для fake-теста подмены ответа процесса."""
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


CLI_WORDS = frozenset(("config", "set", "compute", "instance", "image", "operation", "get", "list", "get-latest-from-family",
                       "create", "start", "delete", "add-labels", "metadata", "options"))


def cli_error(cmd: list[str], code: int, err: str, out: str) -> str:
    """`yc <подкоманда>: код <N>[, <код gRPC>]` — значения аргументов (ID, пути, адреса) не печатаются."""
    op = []
    for w in cmd[1:]:
        if w not in CLI_WORDS:
            break
        op.append(w)
    m = re.search(r"\bcode = (\w+)", err) or re.search(r"\bcode = (\w+)", out)
    grpc = m.group(1) if m and m.group(1) in GRPC_CODES else None
    if grpc == "ResourceExhausted":
        return f"yc {' '.join(op)}: код {code}, {grpc} — not enough resources"
    return f"yc {' '.join(op)}: код {code}" + (f", {grpc}" if grpc else "")


def yc(runner, home: Path, *args: str):
    """`yc <args> --format json` → JSON (пустой вывод — None)."""
    out = runner(["yc", *args, "--format", "json"], home).strip()
    return json.loads(out) if out else None


def yc_home() -> Path:
    return Path(tempfile.mkdtemp(prefix="yc-a3-yc-vm-"))


def yc_profile(runner, home: Path, cfg: dict) -> None:
    yc(runner, home, "config", "set", "service-account-key", cfg["key"])
    yc(runner, home, "config", "set", "folder-id", cfg["folder"])
    yc(runner, home, "config", "set", "cloud-id", cfg["cloud"])


@contextmanager
def yc_session(cfg: dict):
    """Изолированный HOME с профилем SA: удаляется в finally (профиль с путём к ключу не остаётся в /tmp)."""
    home = yc_home()
    try:
        yc_profile(run, home, cfg)
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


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
    """Отказ до первого обращения к API: ключ SA (файл 600), каталог, облако; каталог — только `neral-sanbox`."""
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


# --- state: <state_dir>/<assignment_id>.json, 600, вне git
def state_path(state_dir: Path, aid: str) -> Path:
    return state_dir / f"{aid}.json"


def load_state(state_dir: Path, aid: str) -> dict | None:
    p = state_path(state_dir, aid)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(state_dir: Path, aid: str, **kv) -> dict:
    """Атомарная запись (tmp + rename) с правами 600: известные vm_id/operation_id сохраняются сразу,
    между шагами state переживает падение процесса. Ошибка не стирает state."""
    p = state_path(state_dir, aid)
    st = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    st.update(kv)
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, p)
    return st


def drop_state(state_dir: Path, aid: str) -> None:
    p = state_path(state_dir, aid)
    if p.exists():
        p.unlink()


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


def op_wait(runner, home: Path, op_id: str, timeout: float) -> dict:
    """Ожидание операции (ограничено): done → ответ; не done к таймауту → YcVmError (остатки — код 2)."""
    deadline = time.monotonic() + timeout
    while True:
        op = yc(runner, home, "operation", "get", "--id", op_id)
        if op and op.get("done"):
            return op
        if time.monotonic() >= deadline:
            raise YcVmError(f"операция не завершилась за {timeout:.0f} с", 2)
        time.sleep(5)


def op_error(op: dict) -> str | None:
    err = op.get("error")
    if not err:
        return None
    grpc = err.get("code_name") or ""
    if grpc == "ResourceExhausted":
        return "not enough resources (ResourceExhausted)"
    return f"операция завершилась ошибкой {grpc}".strip()


def public_ip(vm: dict) -> str | None:
    """Динамический one_to_one_nat IPv4 из первого интерфейса; в вывод не печатается — только в state."""
    for iface in vm.get("network_interfaces") or []:
        nat = iface.get("primary_address", {}).get("one_to_one_nat") or {}
        addr = nat.get("address")
        if addr:
            return addr
    return None


def ensure_labels(runner, home: Path, vm_id: str, aid: str, deadline: int) -> None:
    """Дописать недостающие метки задания (после усыновления). Метка уже есть — команда не вызывается."""
    vm = vm_get(runner, home, vm_id) or {}
    labels = vm.get("labels") or {}
    need = {k: v for k, v in (("lab", LABEL_LAB), ("assignment_id", aid), ("vm_deadline", str(deadline)))
            if labels.get(k) != v}
    if need:
        yc(runner, home, "compute", "instance", "add-labels", "--id", vm_id,
           "--labels", ",".join(f"{k}={v}" for k, v in need.items()))


def image_id(runner, home: Path, cfg: dict) -> str:
    """ID образа семейства IMAGE_FAMILY (каталог standard-images); фиксируется в state."""
    return yc(runner, home, "compute", "image", "get-latest-from-family", IMAGE_FAMILY,
              "--folder-id", "standard-images")["id"]


def user_data(pubkey: str) -> str:
    """cloud-init без секретов: только публичный ssh-ключ ВМ заданий (закрытая часть — на lab-ctl)."""
    return f"#cloud-config\nssh_authorized_keys:\n  - {pubkey}\n"


def cmd_create(runner, home: Path, cfg: dict, state_dir: Path, aid: str, deadline: int, zone: str) -> int:
    if zone not in ZONES:
        die(f"зона {zone} не из существующих подсетей default ({', '.join(ZONES)})", 2)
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
    # перед запросом — поиск ВМ с меткой assignment_id: найдена → усыновить, новой не создавать
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        save_state(state_dir, aid, status="unknown", last_error="ВМ с меткой assignment_id больше одной — ручная сверка")
        die(f"{aid}: ВМ с меткой assignment_id больше одной — ручная сверка, ничего не делаю", 3)
    if found:
        if st.get("status") == "ready":
            print(f"{aid}: уже ready — без действий")
            return 0
        vm = found[0]
        save_state(state_dir, aid, vm_id=vm["id"], name=vm.get("name") or name, zone=vm.get("zone_id") or zone,
                   created_at=vm.get("created_at"), vm_deadline=deadline, status="creating", public_ip=public_ip(vm))
        ensure_labels(runner, home, vm["id"], aid, deadline)
        print(f"{aid}: усыновлена существующая ВМ (метки дописаны)")
        vm_id = vm["id"]
    elif st.get("vm_id"):
        # state есть, ВМ по метке нет и GET не отвечает (без имени ВМ не бывает: name атомарен) → unknown, Create не повторяем
        save_state(state_dir, aid, status="unknown", last_error="ВМ по метке не найдена, но в state есть vm_id — ручная сверка")
        die(f"{aid}: в state есть vm_id, ВМ по метке не найдена — unknown, повторное создание запрещено", 3)
    elif st.get("status") == "creating" and not st.get("vm_id"):
        # ответ Create потерян: по метке ровно одна ВМ была бы усыновлена выше; ноль → unknown, Create запрещён
        save_state(state_dir, aid, status="unknown", last_error="ответ Create потерян, ВМ по метке не найдена — ручная сверка")
        die(f"{aid}: ответ Create потерян, ВМ по метке не найдена — unknown, повторный Create запрещён", 3)
    else:
        vm_id = None

    if vm_id is None:
        # свежий Create: сначала основная зона, при not enough resources — одна попытка в запасной
        for z in ((zone, ZONE_SPARE) if zone != ZONE_SPARE else (zone,)):
            save_state(state_dir, aid, status="creating", vm_deadline=deadline, zone=z,
                       name=name)                          # vm_id появится сразу после ответа Create
            try:
                img = image_id(runner, home, cfg)
                op = yc(runner, home, "compute", "instance", "create", name,
                        "--folder-id", cfg["folder"],
                        "--zone", z,
                        "--platform", PLATFORM,
                        "--cores", str(CORES), "--core-fraction", str(CORE_FRACTION), "--memory", str(MEMORY),
                        "--preemptible",
                        "--create-boot-disk", f"type=network-ssd,size={DISK_GB},image-family={IMAGE_FAMILY},"
                                              f"image-folder-id=standard-images,auto-delete=true",
                        "--network-interface", f"security-group-ids={SEC_GROUP},nat-ip-version=ipv4",
                        "--metadata", f"user-data={user_data(pubkey)}",
                        "--metadata-options", ",".join(f"{k}={v}" for k, v in MO_OPTS.items()),
                        "--labels", f"lab={LABEL_LAB},assignment_id={aid},vm_deadline={deadline}",
                        "--async")
            except YcVmError as e:
                if "not enough resources" in str(e) and z != ZONE_SPARE and zone != ZONE_SPARE:
                    print(f"{aid}: not enough resources в зоне {z} — попытка в запасной {ZONE_SPARE}", flush=True)
                    continue
                save_state(state_dir, aid, status="failed", last_error=str(e))
                die(f"{aid}: {e} — ВМ не создана" + (" (обе зоны)" if z == ZONE_SPARE else ""), 1)
            # operation_id и vm_id — сразу: state переживает падение между шагами
            op_id = op.get("id")
            meta = op.get("metadata") or {}
            save_state(state_dir, aid, operation_id=op_id, image_id=img)
            op = op_wait(runner, home, op_id, 300)
            err = op_error(op)
            if err:
                vm = vm_get(runner, home, meta.get("instance_id")) if meta.get("instance_id") else None
                if vm:
                    save_state(state_dir, aid, vm_id=vm["id"], status="unknown",
                               last_error=f"{err} — ВМ создана в состоянии {vm.get('status')}, ручная сверка")
                    die(f"{aid}: {err} — ВМ в состоянии {vm.get('status')}, повторный Create запрещён (unknown)", 3)
                if "not enough resources" in err and z != ZONE_SPARE and zone != ZONE_SPARE:
                    print(f"{aid}: not enough resources в зоне {z} — попытка в запасной {ZONE_SPARE}", flush=True)
                    continue
                save_state(state_dir, aid, status="failed", last_error=err)
                die(f"{aid}: {err} — ВМ не создана" + (" (обе зоны)" if z == ZONE_SPARE else ""), 1)
            vm_id = (op.get("response") or {}).get("id") or meta.get("instance_id")
            if not vm_id:
                save_state(state_dir, aid, status="unknown", last_error="в ответе операции нет instance_id")
                die(f"{aid}: в ответе операции нет instance_id — unknown, ручная сверка", 3)
            save_state(state_dir, aid, vm_id=vm_id, zone=z)
            break

    # готовность: статус RUNNING + адрес
    deadline_t = time.monotonic() + 300
    z = (load_state(state_dir, aid) or {}).get("zone", zone)
    while True:
        vm = vm_get(runner, home, vm_id) or {}
        ip = public_ip(vm)
        if vm.get("status") == "RUNNING" and ip:
            save_state(state_dir, aid, status="ready", public_ip=ip, created_at=vm.get("created_at"), last_error=None)
            print(f"{aid}: ВМ готова (зона {z})")
            return 0
        if time.monotonic() >= deadline_t:
            save_state(state_dir, aid, status="unknown", last_error=f"ВМ не стала RUNNING за 300 с ({vm.get('status')})")
            die(f"{aid}: ВМ не стала RUNNING за 300 с (статус {vm.get('status')}) — ручная сверка", 3)
        time.sleep(5)


def cmd_status(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid)
    if not st:
        die(f"{aid}: state нет — сначала create или find", 1)
    found = vm_find(runner, home, aid)
    vm = None
    if len(found) > 1:
        print(f"{aid}: ВМ с меткой assignment_id — {len(found)} (unknown, ручная сверка); провайдер: не определён")
        return 3
    if found:
        vm = found[0]
    elif st.get("vm_id"):
        vm = vm_get(runner, home, st["vm_id"])
    print(f"{aid}: state={st.get('status')}, провайдер={vm.get('status') if vm else 'нет'}"
          f"{' (destroyed, GET → 404)' if not vm and st.get('status') == 'destroyed' else ''}")
    return 0


def cmd_find(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    found = vm_find(runner, home, aid)
    if len(found) != 1:
        print(f"{aid}: ВМ по метке assignment_id — {len(found)} (ожидалась одна)")
        return 3 if found else 1
    vm = found[0]
    save_state(state_dir, aid, vm_id=vm["id"], name=vm.get("name"), zone=vm.get("zone_id"),
               created_at=vm.get("created_at"), status="creating", public_ip=public_ip(vm))
    print(f"{aid}: найдена ВМ {vm.get('name')} ({vm.get('status')})")
    return 0


def cmd_start(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid) or {}
    if st.get("status") == "destroyed":
        die(f"{aid}: ВМ уничтожена — start не имеет смысла", 1)
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        save_state(state_dir, aid, status="unknown", last_error="ВМ с меткой больше одной — ручная сверка")
        die(f"{aid}: ВМ с меткой assignment_id больше одной — ручная сверка", 3)
    vm = found[0] if found else (vm_get(runner, home, st["vm_id"]) if st.get("vm_id") else None)
    if not vm:
        save_state(state_dir, aid, status="unknown", last_error="ВМ не найдена — ручная сверка")
        die(f"{aid}: ВМ не найдена (state={'есть' if st else 'нет'}) — ручная сверка", 3)
    if (vm.get("labels") or {}).get("lab") != LABEL_LAB:
        die(f"{aid}: ВМ без метки lab={LABEL_LAB} — чужая, не трогаю", 1)
    deadline = int(st.get("vm_deadline") or (vm.get("labels") or {}).get("vm_deadline") or 0)
    if deadline and time.time() >= deadline:
        die(f"{aid}: vm_deadline истёк — ВМ просрочена, start не запускаю", 1)
    status = vm.get("status")
    if status == "RUNNING":
        save_state(state_dir, aid, status="ready", public_ip=public_ip(vm), last_error=None)
        print(f"{aid}: уже RUNNING — адрес перечитан")
        return 0
    if status != "STOPPED":
        die(f"{aid}: ВМ в состоянии {status} — start только для STOPPED", 1)
    try:
        op = yc(runner, home, "compute", "instance", "start", "--id", vm["id"], "--async")
    except YcVmError as e:
        if "not enough resources" in str(e):
            save_state(state_dir, aid, status="stopped", last_error=str(e))
            die(f"{aid}: {e} — ВМ остановлена, повторит reaper", 1)
        raise
    op_wait(runner, home, op.get("id"), 300)
    vm = vm_get(runner, home, vm["id"]) or {}
    ip = public_ip(vm)
    if vm.get("status") == "RUNNING" and ip:
        save_state(state_dir, aid, status="ready", public_ip=ip, last_error=None)
        print(f"{aid}: ВМ запущена, адрес перечитан (зона {vm.get('zone_id')})")
        return 0
    save_state(state_dir, aid, status="stopped", last_error=f"start: статус {vm.get('status')}")
    die(f"{aid}: start: ВМ в состоянии {vm.get('status')}", 2)


def cmd_destroy(runner, home: Path, cfg: dict, state_dir: Path, aid: str) -> int:
    st = load_state(state_dir, aid) or {}
    if st.get("status") == "destroyed":
        print(f"{aid}: уже destroyed — без действий")
        return 0
    found = vm_find(runner, home, aid)
    if len(found) > 1:
        save_state(state_dir, aid, status="unknown", last_error="ВМ с меткой больше одной — ручная сверка")
        die(f"{aid}: ВМ с меткой assignment_id больше одной — ручная сверка, ничего не удаляю", 3)
    vm = found[0] if found else None
    if vm is None and st.get("vm_id"):
        vm = vm_get(runner, home, st["vm_id"])
    if not vm:
        if st.get("vm_id"):
            save_state(state_dir, aid, status="destroyed", public_ip=None, last_error=None)
            print(f"{aid}: ВМ уже нет — destroyed")
            return 0
        die(f"{aid}: state и ВМ по метке отсутствуют — удалять нечего", 1)
    if (vm.get("labels") or {}).get("lab") != LABEL_LAB:
        die(f"{aid}: ВМ без метки lab={LABEL_LAB} — чужая, не удаляю", 1)
    save_state(state_dir, aid, vm_id=vm["id"], status="destroying")
    try:
        op = yc(runner, home, "compute", "instance", "delete", "--id", vm["id"], "--async")
    except YcVmError as e:
        save_state(state_dir, aid, status="destroying", last_error=str(e))
        die(f"{aid}: {e} — повторите destroy или удалите вручную", 2)
    op_wait(runner, home, op.get("id"), 300)
    if vm_get(runner, home, vm["id"]) is not None:
        save_state(state_dir, aid, status="destroying", last_error="ВМ не исчезла после операции delete")
        die(f"{aid}: ВМ не исчезла после delete — повторите destroy или удалите вручную", 2)
    save_state(state_dir, aid, status="destroyed", public_ip=None, last_error=None)
    print(f"{aid}: удалена (диски auto-delete)")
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
        print(f"ВМ {v.get('name')}: {v.get('status')}, labels.lab={lab or '—'}"
              f"{', assignment_id=' + aid if aid else ''}{left}")
        rows += 1
    if not rows:
        print("ВМ каталога: нет")
    return 0


# --- аргументы
def main(argv: list[str]) -> int:
    inv_path = Path(os.environ.get("NERAL_SANBOX_INVENTORY")
                    or (HERE.parent.parent.parent / "devops" / "servers" / "neral-sanbox" / "inventory.env"))
    if not inv_path.is_file():
        die("нет inventory.env (NERAL_SANBOX_INVENTORY) — см. devops/servers/neral-sanbox/inventory.env.example", 2)
    state_dir = Path(os.environ.get("YC_VM_STATE_DIR") or os.path.expanduser("~/.local/state/neral-yc-vm"))
    cmd = argv[1] if len(argv) > 1 else ""
    aid = argv[2] if len(argv) > 2 else ""
    if cmd in ("create", "status", "start", "destroy", "find") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", aid or ""):
        die("assignment_id: 1–64 символа [A-Za-z0-9._-], без слэшей и пробелов", 2)
    if cmd == "create":
        deadline_s = argv[3] if len(argv) > 3 else ""
        if not re.fullmatch(r"\d{9,12}", deadline_s):
            die(f"{aid}: vm_deadline должен быть unix-временем (UTC), получено «{deadline_s}»", 2)
    try:
        inv = load_inventory(inv_path)
    except OSError as e:
        die(f"inventory.env не читается ({type(e).__name__})", 2)
    cfg = check_inv(inv)
    try:
        with yc_session(cfg) as home:
            if cmd == "create":
                return cmd_create(run, home, cfg, state_dir, aid, int(deadline_s),
                                  argv[4] if len(argv) > 4 else ZONE_DEFAULT)
            if cmd == "status":
                return cmd_status(run, home, cfg, state_dir, aid)
            if cmd == "start":
                return cmd_start(run, home, cfg, state_dir, aid)
            if cmd == "destroy":
                return cmd_destroy(run, home, cfg, state_dir, aid)
            if cmd == "find":
                return cmd_find(run, home, cfg, state_dir, aid)
            if cmd == "list":
                return cmd_list(run, home, cfg)
    except YcVmError as e:
        die(str(e), e.code)
    except OSError as e:
        die(f"ошибка окружения ({type(e).__name__}): yc не запускается или ключ SA недоступен", 2)
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
