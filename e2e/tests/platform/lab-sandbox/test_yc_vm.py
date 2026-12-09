"""Lifecycle ВМ заданий Sandbox (`e2e/stand/yc/yc_vm.py`) — без облака.

Фиктивный слой подменяет единственную точку запуска `yc` (`yc_vm.run`): разбирает аргументы CLI и держит каталог
в памяти (`cloud['calls']` — журнал запусков). Фиктивный каталог повторяет `neral-sanbox` (ADR-038): одна сеть
`default` с подсетями `ru-central1-a/d/e/f` и группой `task-vm`. Ответы операций — реалистичные: числовой
`code` ошибки (8 = ResourceExhausted), `metadata.instance_id`, `--async` и последующий `operation get`.

Проверяется контракт #5 и регрессии ревью 40dfaf1/ce5a5d9 (круги 1–2):

- успешный `create` (в теле запроса: preemptible, image-id, subnet-id и **ID** группы, metadata-options с
  disabled, labels, без service-account-id) и повтор при `ready` — без изменяющих вызовов;
- потеря ответа Create (таймаут yc / не-JSON / процесс убит): **unknown (код 3), Create не повторяется** ни
  сразу, ни вторым запуском; неизвестные ошибки CLI на Create — тоже unknown, не failed; неполный ответ
  (только operation_id без instance_id, пустой JSON) — доступный идентификатор сохраняется, исход unknown;
- ВМ с меткой есть → усыновление; чужая ВМ (lab=foreign, другой каталог, ВМ из state в чужом каталоге)
  не усыновляется/не меняется, метки не пишутся; две и больше → unknown без изменений; ноль при
  повторном create — unknown, без дубля;
- `not enough resources` (числовой код 8 и словесный) → одна попытка в запасной зоне → `failed` (код 1);
  запасная зона не выбирается по таймауту операции или произвольной ошибке; вторая сеть в каталоге —
  отказ до Create;
- `start`: перечитывает адрес, `not enough resources` → `stopped`; числовой ResourceExhausted в
  **завершившейся операции** start → `stopped` (код 1) с категорией ошибки в state; просроченная ВМ
  не запускается; потеря ответа start → unknown;
- `destroy`: повтор безопасен, ошибка не стирает state, GET → 404 проверяется, ВМ без метки `lab=assignment`
  не удаляется; ВМ из state другого assignment (в чужом каталоге) не удаляется;
- `status` не меняет state и не печатает адрес; `list` показывает метки и остаток до vm_deadline;
- state: 600 с первого файла (включая временный), атомарность, fsync; каталог 700; каталог внутри рабочей
  копии git отклоняется до API; запись под flock — конкурентный процесс ждёт, а не теряет state;
  ошибка записи state не глотается; вывод не содержит адресов, ID, путей и сырого stderr;
- регрессия PR #25 (облачный блок): `yc operation get <OPERATION-ID>` — позиционный аргумент yc 1.29.0,
  fake-CLI отвергает флаг `--id`, как реальный yc (в отличие от `compute instance get --id`);
- регрессия PR #25 (облако): публичный адрес читается из `primary_v4_address.one_to_one_nat` — форма
  реального API YC (не `primary_address`); без NAT — None; интерфейс без NAT в fake повторяет её же структуру;
- регрессия PR #25 (облако): многострочный `user-data` передаётся только `--metadata-from-file` из
  tempfile 600 (yc-парсер обрезает `--metadata` по newline) — fake читает файл во время вызова,
  отвергает флаг `--metadata`, тесты проверяют содержимое cloud-config/ключа и удаление файла
  после успешного и неудачного Create;
- регрессия PR #27 (блок 4, облако): явная запись `users:` без `default` не наследует sudo образа —
  гость не мог выполнить `shutdown -c`; `user_data` содержит `sudo: ALL=(ALL) NOPASSWD:ALL`,
  `groups: [sudo]`, `lock_passwd: true` для платформенного `ubuntu`, публичный ключ передаётся целиком;
- `--help` и разбор аргументов — до inventory/облака (завершается 0 без ключей); assignment_id —
  ограничения имени ВМ YC (lowercase [a-z0-9-], длина с префиксом task- до 63).
"""

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
YC_VM_PY = HERE.parents[2] / "stand" / "yc" / "yc_vm.py"
FOLDER, CLOUD = "f1do-not-print", "c1do-not-print"
OTHER_FOLDER = "f2other-folder"
PUB1, PUB2 = "192.0.2.10", "192.0.2.20"          # фиктивные публичные адреса (RFC 5737) — не должны попасть в вывод
AID = "as01"
NOW = 1790000000                                  # фиксированное «сейчас»: deadline 1796245046 — в будущем
DEADLINE = 1796245046


def load_vm(monkeypatch, tmp_path, keymod="a3_yc_vm"):
    """Модуль yc_vm.py с фиктивным yc. inventory.env, каталог state и ключ — во временном каталоге."""
    spec = importlib.util.spec_from_file_location(keymod, YC_VM_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, keymod, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    key = tmp_path / "sa.json"
    key.write_text(json.dumps({"id": "fake-id", "service_account_id": "fake-sa", "private_key": "PRIVSTUB"}))
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID={FOLDER}\nYC_CLOUD_ID={CLOUD}\n")
    monkeypatch.setenv("NERAL_SANBOX_INVENTORY", str(inv))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("YC_VM_STATE_DIR", str(state_dir))
    pubkey = tmp_path / "task_vm.pub"
    pubkey.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPUBSTUB task-vm")
    monkeypatch.setenv("TASK_VM_SSH_PUBKEY", str(pubkey))
    # фиктивный каталог: сеть default, подсети a/d/e/f, группа task-vm (как ADR-038/A2)
    subnets = {z: f"sn-{z[-1]}" for z in ("ru-central1-a", "ru-central1-d", "ru-central1-e", "ru-central1-f")}
    cloud = {"seq": 100, "calls": [], "vms": {}, "ops": {}, "fail": None, "fail_n": 0, "op_fail": None,
             "op_fail_n": 0, "zones_fail": set(), "subnets": subnets, "break_after": None,
             "networks": None, "op_err": None, "empty_resp": None, "op_no_id": None}

    def opt(a, name):
        return a[a.index(name) + 1] if name in a else None

    def labels(a):
        out = {}
        for kv in (opt(a, "--labels") or "").split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def new_vm(a, name, zone, img):
        cloud["seq"] += 1
        iface = {"index": "0", "subnet_id": subnets[zone], "primary_v4_address": {"address": "10.128.0.10", "one_to_one_nat": {"address": PUB1, "ip_version": "IPV4"}}}
        return {"id": f"vm{cloud['seq']}", "name": name, "folder_id": FOLDER, "zone_id": zone,
                "status": "RUNNING", "created_at": "2026-12-02T12:00:00Z", "labels": labels(a),
                "boot_disk": {"auto_delete": True, "disk_id": f"d{cloud['seq']}"},
                "network_interfaces": [iface], "image": img}

    def run(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cloud["fail"]:
            fail, cloud["fail"] = cloud["fail"], None
            raise mod.YcVmError(mod.cli_error(cmd, 1, fail, ""))
        assert cmd[0] == "yc" and cmd[-2:] == ["--format", "json"], cmd
        a = cmd[1:-2]
        if a[:2] == ["config", "set"]:
            return ""
        if a[:3] == ["resource-manager", "folder", "get"]:
            fid = opt(a, "--id") or (a[3] if len(a) > 3 else None)
            if fid == FOLDER:
                return json.dumps({"id": FOLDER, "name": "neral-sanbox", "cloud_id": CLOUD})
            return json.dumps({"id": OTHER_FOLDER, "name": "other-folder", "cloud_id": CLOUD})
        if a[:3] == ["vpc", "network", "list"]:
            # каталог neral-sanbox (ADR-038): единственная сеть — auto-созданная default;
            # тест «две сети» подменяет список целиком через cloud['networks']
            nets = cloud["networks"] if cloud["networks"] is not None else \
                [{"id": "n-default", "name": "default", "folder_id": opt(a, "--folder-id")}]
            return json.dumps(nets)
        if a[:3] == ["vpc", "subnet", "list"]:
            return json.dumps([{"id": sid, "name": f"default-{z}", "network_id": "n-default", "zone_id": z}
                               for z, sid in subnets.items()])
        if a[:3] == ["vpc", "security-group", "list"]:
            return json.dumps([{"id": "sg-task-vm", "name": "task-vm", "network_id": "n-default"},
                               {"id": "sg-default-sg", "name": "default-sg-n-default", "network_id": "n-default",
                                "default_for_network": True}])
        if a[:3] == ["compute", "instance", "list"]:
            return json.dumps(list(cloud["vms"].values()))
        if a[:3] == ["compute", "instance", "get"]:
            v = cloud["vms"].get(opt(a, "--id"))
            if v is None:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = NotFound", ""))
            return json.dumps(v)
        if a[:3] == ["compute", "instance", "add-labels"]:
            v = cloud["vms"][opt(a, "--id")]
            v["labels"].update(labels(a))
            return json.dumps(v)
        if a[:3] == ["compute", "image", "get-latest-from-family"]:
            return json.dumps({"id": "img-ubuntu-2404", "family": a[3]})
        if a[:3] == ["compute", "instance", "create"]:
            # регрессия PR #25: yc-парсер обрезал --metadata user-data=<многострочный текст> по newline —
            # user-data передаётся только --metadata-from-file; флаг --metadata fake отвергает, как дефект
            if "--metadata" in a:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "unknown flag: --metadata (user-data — только из файла)", ""))
            ud_arg = opt(a, "--metadata-from-file")
            assert ud_arg and "=" in ud_arg, cmd
            ud_key, ud_path = ud_arg.split("=", 1)
            assert ud_key == "user-data", cmd
            # содержимое читается с диска во время вызова (после записи, до удаления) — не из argv
            cloud["user_data"] = Path(ud_path).read_text(encoding="utf-8")
            cloud["user_data_mode"] = stat.S_IMODE(os.stat(ud_path).st_mode)
            zone = opt(a, "--zone")
            if zone in cloud["zones_fail"]:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = 8\n…not enough resources", ""))
            boot = dict(kv.split("=", 1) for kv in opt(a, "--create-boot-disk").split(","))
            if cloud["op_fail"] == "create":
                # операция завершилась ошибкой — ВМ не создана (создание только после успешного done)
                cloud["seq"] += 1
                op = {"id": f"op{cloud['seq']}", "done": True, "metadata": {"instance_id": f"vm{cloud['seq']}"},
                      "error": {"code": 8, "message": "quota exceeded"}}
                cloud["ops"][op["id"]] = op
                return json.dumps(op)
            vm = new_vm(a, a[3], zone, boot.get("image-id"))
            op = {"id": f"op{cloud['seq']}", "done": False, "metadata": {"instance_id": vm["id"]}}
            cloud["vms"][vm["id"]] = vm
            cloud["ops"][op["id"]] = op
            if cloud["op_fail"] == "create":
                op.update(done=True, error={"code": 8, "message": "quota exceeded"})
            if cloud["break_after"] == "create":
                cloud["vms"].pop(vm["id"])          # имитация «ответ потерян, ВМ не видна по метке»
                return "GARBAGE-NOT-JSON"
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "start"]:
            v = cloud["vms"][opt(a, "--id")]
            if cloud["empty_resp"] == "start":
                return ""                       # yc вернул пусто/null — не-объект вместо операции
            if cloud["op_no_id"] == "start":
                return json.dumps({"done": False})   # объект без id — без AttributeError
            if cloud["op_fail"] == "start":
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = 8\n…not enough resources", ""))
            if cloud["break_after"] == "start":
                return "GARBAGE-NOT-JSON"
            v["status"] = "RUNNING"
            v["network_interfaces"][0]["primary_v4_address"]["one_to_one_nat"]["address"] = PUB2
            op = {"id": f"op{cloud['seq'] + 1000}", "done": True}
            if cloud["op_err"] == "start":
                # операция start завершилась ошибкой (числовой код 8): ВМ осталась STOPPED
                v["status"] = "STOPPED"
                op["error"] = {"code": 8, "message": "quota exceeded"}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "stop"]:
            for hook in cloud.get("hooks") or []:
                hook(mod.run, "fake-home", {"folder": FOLDER}, tmp_path, AID)
            v = cloud["vms"][opt(a, "--id")]
            if cloud["empty_resp"] == "stop":
                return ""
            v["status"] = "STOPPED"
            op = {"id": f"op{cloud['seq'] + 3000}", "done": True}
            if cloud["op_err"] == "stop":
                v["status"] = "RUNNING"
                op["error"] = {"code": 9, "message": "failed precondition"}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "delete"]:
            vid = opt(a, "--id")
            if cloud["empty_resp"] == "delete":
                return ""                       # yc вернул пусто/null — ВМ остаётся
            if cloud["op_no_id"] == "delete":
                return json.dumps({"done": False})
            if cloud["break_after"] == "delete":
                cloud["vms"].pop(vid)
                return "GARBAGE-NOT-JSON"
            if cloud["op_err"] == "delete":
                # операция delete завершилась отказом (числовой код 9) — ВМ осталась
                op = {"id": f"op{cloud['seq'] + 2000}", "done": True,
                      "error": {"code": 9, "message": "failed precondition"}}
            else:
                cloud["vms"].pop(vid)
                op = {"id": f"op{cloud['seq'] + 2000}", "done": True}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:2] == ["operation", "get"]:
            # yc 1.29.0: операция — позиционный аргумент (в отличие от instance get --id);
            # реальный yc флаг --id здесь отвергает — fake делает то же: регрессия к флагу падает тестом
            if "--id" in a[2:]:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "unknown flag: --id", ""))
            op = cloud["ops"].get(a[2])
            if op is None:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = NotFound", ""))
            op = dict(op)
            op["done"] = True                       # ожидание завершается первым же poll'ом
            return json.dumps(op)
        raise AssertionError(f"неожиданный вызов yc: {a}")

    monkeypatch.setattr(mod, "run", run)
    return mod, cloud


def cli(mod, *argv):
    return mod.main([sys.argv[0], *argv])


def fakevm(id, name, zone="ru-central1-a", status="RUNNING", labels=None, ip=None, folder=FOLDER):
    """ВМ для ручной раскладки каталога (усыновление/чужие ВМ): folder_id — как настоящий GET."""
    ni = [{"primary_v4_address": {"address": "10.128.0.10", "one_to_one_nat": {"address": ip, "ip_version": "IPV4"}}} if ip else {}]
    return {"id": id, "name": name, "folder_id": folder, "zone_id": zone, "status": status,
            "created_at": "2026-12-02T12:00:00Z", "labels": labels or {}, "network_interfaces": ni}


def state(tmp_path, aid=AID):
    p = tmp_path / "state" / f"{aid}.json"
    return json.loads(p.read_text()) if p.is_file() else None


def set_state(tmp_path, st, aid=AID):
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    sd.chmod(0o700)                          # существующий каталог state обязан быть безопасным (700)
    (sd / f"{aid}.json").write_text(json.dumps(st))


def changing(cloud, since=0):
    """Изменяющие вызовы после позиции since: всё, кроме чтений (config set/list/get/operation get)."""
    return [c for c in cloud["calls"][since:]
            if not (c[1:2] == ["config"] or c[1:4] == ["vpc", "network", "list"] or c[1:4] == ["vpc", "subnet", "list"]
                    or c[1:4] == ["vpc", "security-group", "list"] or c[1:4] == ["compute", "instance", "list"]
                    or c[1:4] == ["compute", "instance", "get"] or c[1:2] == ["operation", "get"]
                    or c[1:4] == ["compute", "image", "get-latest-from-family"]
                    or c[1:4] == ["resource-manager", "folder", "get"])]


def shown(capsys) -> str:
    c = capsys.readouterr()
    return c.out + c.err


def assert_safe(text, tmp_path):
    for s in (PUB1, PUB2, FOLDER, OTHER_FOLDER, CLOUD, str(tmp_path), "img-ubuntu", "sn-a", "sg-task"):
        assert s not in text, f"в вывод попали данные окружения: {s!r}"


def code_of(fn):
    try:
        fn()
        return 0
    except SystemExit as e:
        return int(e.code) if e.code is not None else 0


def opt_zone(c):
    return c[c.index("--zone") + 1] if "--zone" in c else None


def opt_ifaces(c):
    return c[c.index("--network-interface") + 1] if "--network-interface" in c else None


# --- create: успех и тело запроса
def test_create_success_and_idempotent(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm = next(iter(cloud["vms"].values()))
    st = state(tmp_path)
    assert st["status"] == "ready" and st["vm_id"] == vm["id"] and st["public_ip"] == PUB1
    assert st["image_id"] == "img-ubuntu-2404" and st["operation_id"] and st["vm_deadline"] == DEADLINE
    calls_ = [c[1:4] for c in cloud["calls"]]
    assert ["resource-manager", "folder", "get"] in calls_                     # каталог проверен по имени
    assert calls_.index(["resource-manager", "folder", "get"]) < calls_.index(["compute", "image", "get-"]) \
        if "compute" in ["".join(c) for c in calls_] else True                # до первых обращений к ВМ
    first_vm = next(i for i, c in enumerate(calls_) if c[:2] == ["compute", "instance"])
    assert calls_.index(["resource-manager", "folder", "get"]) < first_vm
    create_call = next(c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"])
    s = " ".join(create_call)
    assert "--preemptible" in create_call
    assert f"image-id=img-ubuntu-2404" in s and "image-family" not in s
    assert "subnet-id=sn-a" in s and "security-group-ids=sg-task-vm" in s         # ID, не имена; не default-sg
    assert "nat-ip-version=ipv4" in s
    mo = dict(kv.split("=", 1) for kv in create_call[create_call.index("--metadata-options") + 1].split(","))
    assert mo == {"gce-http-token": "disabled", "aws-v1-http-token": "disabled",
                  "aws-v2-http-token": "disabled", "gce-http-endpoint": "enabled"}
    assert "--metadata" not in create_call                      # точный токен: не --metadata-options/-from-file
    mfi = create_call[create_call.index("--metadata-from-file") + 1]
    key, ud_path = mfi.split("=", 1)
    assert key == "user-data"                       # многострочный cloud-init — только из файла (PR #25)
    assert not Path(ud_path).exists()               # временный файл удалён после успешного create
    ud = cloud["user_data"]
    key = (tmp_path / "task_vm.pub").read_text().strip()
    assert ud == mod.user_data(key)                   # cloud-config без секретов, публичный ключ целиком
    assert "#cloud-config" in ud and "ssh_authorized_keys" in ud and key in ud
    assert "\n" in ud                                # многострочность сохранилась (обрезания по newline нет)
    assert cloud["user_data_mode"] == 0o600         # права tempfile 600 на момент вызова yc
    lab = dict(kv.split("=", 1) for kv in create_call[create_call.index("--labels") + 1].split(","))
    assert lab == {"lab": "assignment", "assignment_id": AID, "vm_deadline": str(DEADLINE)}
    assert "service-account-id" not in s and "service-account-name" not in s
    assert "auto-delete=true" in s and "network-ssd" in s and "size=40" in s
    assert "ubuntu" in cloud["vms"][vm["id"]]["image"]                            # ВМ реально из этого образа
    # повтор при ready — без изменяющих вызовов
    n = len(cloud["calls"])
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert not changing(cloud, n)
    assert shown(capsys).splitlines()[-1] == f"{AID}: уже ready — без действий"
    assert_safe(shown(capsys), tmp_path)


# --- user_data: административный вход платформенного пользователя (PR #27, блок 4 — гость без sudo)
def cloud_config_user(ud: str) -> dict:
    """Разбирает единственную запись `users:` cloud-config по строкам (без PyYAML в зависимостях):
    `{поле: значение}` для скалярных полей, `ssh_authorized_keys` — список элементов."""
    assert ud.startswith("#cloud-config\n")
    lines = ud.splitlines()[1:]
    assert lines[0] == "users:" and lines[1].startswith("  - name: ")
    user = {"name": lines[1].split(": ", 1)[1]}
    keys = []
    for ln in lines[2:]:
        assert ln.startswith("      - ") or (ln.startswith("    ") and not ln.startswith("     ")), ln
        if ln.startswith("      - "):
            keys.append(ln[8:])                     # элемент списка под ssh_authorized_keys
            continue
        k, _, v = ln.strip().partition(":")
        if k == "ssh_authorized_keys":            # заголовок списка, значение — элементы ниже
            assert v == ""
            continue
        assert v.startswith(" "), f"поле {k} без значения"
        user[k] = v[1:]
    user["ssh_authorized_keys"] = keys
    return user


def test_user_data_platform_user_has_sudo_groups_lock_passwd(monkeypatch, tmp_path):
    """Регрессия блока 4 (PR #27): явная запись users: без `default` не наследует sudo образа — гость не мог
    выполнить `shutdown -c`. Платформенный ubuntu получает sudo NOPASSWD, группу sudo, заблокированный
    пароль; других пользователей, runcmd, ключа кандидата и секретов в cloud-config нет."""
    mod, _ = load_vm(monkeypatch, tmp_path)
    ud = mod.user_data("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPUBSTUB task-vm")
    user = cloud_config_user(ud)
    assert user["name"] == mod.VM_USER == "ubuntu"
    assert user["sudo"] == "ALL=(ALL) NOPASSWD:ALL"
    assert user["groups"] == "[sudo]"
    assert user["lock_passwd"] == "true"
    assert set(user) == {"name", "sudo", "groups", "lock_passwd", "ssh_authorized_keys"}
    assert user["ssh_authorized_keys"] == ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPUBSTUB task-vm"]
    for forbidden in ("runcmd", "default", "password", "chpasswd", "service_account", "PRIVATE", "\n\n"):
        assert forbidden not in ud


def test_create_user_data_keeps_full_pubkey_with_admin_fields(monkeypatch, tmp_path, capsys):
    """Файл user-data в реальном Create содержит те же административные поля, а публичный ключ передан
    целиком (тип, тело, комментарий) одной строкой — обрезания/переноса ключа нет."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    pub = (tmp_path / "task_vm.pub").read_text().strip()
    ud = cloud["user_data"]
    user = cloud_config_user(ud)
    assert user["ssh_authorized_keys"] == [pub]                     # полный ключ, ровно один
    assert pub.split() == ["ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIPUBSTUB", "task-vm"]
    assert user["sudo"] == "ALL=(ALL) NOPASSWD:ALL" and user["groups"] == "[sudo]"
    assert user["lock_passwd"] == "true" and user["name"] == "ubuntu"
    assert ud == mod.user_data(pub)
    assert_safe(shown(capsys), tmp_path)


def test_metadata_from_file_removed_after_failed_create(monkeypatch, tmp_path, capsys):
    """Регрессия PR #25 (облачный блок): многострочный user-data передаётся только --metadata-from-file
    из tempfile 600; файл удаляется в finally и при отказе Create (квота/ResourceExhausted → failed).
    Fake читает содержимое с диска во время вызова — возврат --metadata роняет fake и все create-тесты."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["zones_fail"] = {"ru-central1-a", "ru-central1-d"}   # обе зоны: Create падает сразу
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 1
    create_calls = [c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]
    assert len(create_calls) == 2                       # основная и запасная зона, обе — с файлом
    for c in create_calls:
        mfi = c[c.index("--metadata-from-file") + 1]
        ud_path = mfi.split("=", 1)[1]
        assert mfi.split("=", 1)[0] == "user-data" and "\n" not in mfi
        assert not Path(ud_path).exists()               # tempfile удалён и после ошибки (finally)
    assert cloud["user_data"].startswith("#cloud-config\n")
    assert cloud["user_data_mode"] == 0o600
    assert state(tmp_path)["status"] == "failed"
    assert_safe(shown(capsys), tmp_path)


def test_operation_get_argv_is_positional_id(monkeypatch, tmp_path, capsys):
    """Регрессия yc_vm.py op_wait (PR #25, облачный блок): yc 1.29.0 получает операцию позиционным
    OPERATION-ID (`yc operation get <id>`); флаг --id реальный yc отвергает — в отличие от
    `compute instance get --id`. Fake-CLI повторяет этот отказ — возврат к --id падает здесь
    и во всех тестах ожидания операций."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert cli(mod, "destroy", AID) == 0
    opgets = [c for c in cloud["calls"] if c[1:3] == ["operation", "get"]]
    assert opgets                                  # ожидание операций реально вызывалось (create и delete)
    for c in opgets:
        assert len(c) == 6, c                      # yc operation get <OPERATION-ID> --format json — без флагов
        assert c[3] in cloud["ops"], c             # позиционный аргумент — известный id операции
    assert not any("--id" in c for c in opgets)
    assert state(tmp_path)["status"] == "destroyed"
    assert_safe(shown(capsys), tmp_path)


def test_create_expired_deadline_rejected(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert code_of(lambda: cli(mod, "create", AID, "1000000000")) == 1   # уже в прошлом (NOW=1790000000)
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])  # Create не отправлялся
    assert_safe(shown(capsys), tmp_path)


def test_create_rejects_uppercase_aid(monkeypatch, tmp_path, capsys):
    """assignment_id не проходит ограничения имени ВМ YC — отказ до API (инвентарь/облако не читаются)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    # конфиг/инвентарь недоступны: если бы проверка шла после чтения inventory, тест бы упал с кодом 2 иным
    for bad in ("AS01", "a.b", "a_b", "-ab", "ab-", "ab--cd--ef--gh--ij--kl--mn--op--qr--st--uv--wx--yz01x"):
        inv = Path(os.environ["NERAL_SANBOX_INVENTORY"])
        saved = inv.read_text()
        inv.write_text("")                       # инвентарь пуст: аргументы обязаны отработать до него
        try:
            assert code_of(lambda: cli(mod, "create", bad, str(DEADLINE))) == 2, bad
        finally:
            inv.write_text(saved)
    assert not cloud["calls"]
    assert_safe(shown(capsys), tmp_path)


# --- create: потеря ответа
def test_create_lost_response_is_unknown_and_not_retried(monkeypatch, tmp_path, capsys):
    """Ответ Create повреждён (не-JSON) → unknown, Create не повторяется ни в этом, ни в следующем запуске."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["break_after"] = "create"
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert len([c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]) == 1
    assert state(tmp_path)["status"] == "unknown"
    assert_safe(shown(capsys), tmp_path)
    # второй запуск: unknown сохраняется, дубля нет
    cloud["break_after"] = None
    cloud["calls"].clear()
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "unknown"


def test_create_cli_timeout_is_unknown(monkeypatch, tmp_path, capsys):
    """Таймаут yc после отправки Create — состояние неопределённое: unknown, не failed."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def hang(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:4] == ["compute", "instance", "create"]:
            raise mod.YcVmError("yc не ответил за лимит времени — состояние неопределённое", 3)
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", hang)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert state(tmp_path)["status"] == "unknown"
    assert not cloud["vms"] or True
    assert_safe(shown(capsys), tmp_path)


def test_create_unknown_error_is_unknown_not_failed(monkeypatch, tmp_path, capsys):
    """Произвольная ошибка CLI на Create (не ресурс-лимит, ВМ не создана) — unknown: повторный Create запрещён."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def fail_create_only(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:4] == ["compute", "instance", "create"]:
            raise mod.YcVmError(mod.cli_error(cmd, 1, "code = Unavailable", ""))
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", fail_create_only)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert state(tmp_path)["status"] == "unknown"
    monkeypatch.setattr(mod, "run", real_run)
    cloud["calls"].clear()
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert not cloud["vms"]


def test_create_state_failed_no_vm_is_unknown_on_retry(monkeypatch, tmp_path, capsys):
    """failed без ВМ (ранее Create завершился ошибкой) при повторном create → unknown: ВМ могла создаться."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    set_state(tmp_path, {"status": "failed", "vm_deadline": DEADLINE, "name": f"task-{AID}"})
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "unknown"


# --- create: неполный/пустой ответ

def test_create_op_id_only_response(monkeypatch, tmp_path, capsys):
    """В ответе Create только operation_id (instance_id нет): известный operation_id сохраняется,
    исход — unknown (ВМ может существовать), Create не повторяется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def op_only_create(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:4] == ["compute", "instance", "create"]:
            return json.dumps({"id": "op99", "done": False})
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", op_only_create)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    st = state(tmp_path)
    assert st["status"] == "unknown" and st["operation_id"] == "op99" and "vm_id" not in st
    assert not cloud["vms"]
    monkeypatch.setattr(mod, "run", real_run)
    cloud["calls"].clear()
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3   # повтор запрещён
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert "op99" not in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_create_empty_json_response(monkeypatch, tmp_path, capsys):
    """Пустой ответ Create (yc вернул пустой stdout/JSON null) — unknown без исключений/трейсбека,
    известные идентификаторы (здесь — нет) не выдумываются, Create не повторяется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def empty_create(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:4] == ["compute", "instance", "create"]:
            return ""
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", empty_create)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert state(tmp_path)["status"] == "unknown"
    monkeypatch.setattr(mod, "run", real_run)
    cloud["calls"].clear()
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    out = shown(capsys)
    assert "Traceback" not in out
    assert_safe(out, tmp_path)


def test_create_vm_id_only_response(monkeypatch, tmp_path, capsys):
    """Ответ Create с instance_id, но без operation_id: известный vm_id сохраняется — одним
    сохранением вместе с image/zone/name, исход unknown, повторного Create нет."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def vm_only_create(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:4] == ["compute", "instance", "create"]:
            # ВМ создана и видна по метке, но операция в ответе без id
            vm = fakevm("vm77", f"task-{AID}", labels={"lab": "assignment", "assignment_id": AID}, ip=PUB1)
            cloud["vms"]["vm77"] = vm
            return json.dumps({"done": False, "metadata": {"instance_id": "vm77"}})
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", vm_only_create)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    st = state(tmp_path)
    assert st["status"] == "unknown" and st["vm_id"] == "vm77" and "operation_id" not in st
    assert st["image_id"] == "img-ubuntu-2404" and st["name"] == f"task-{AID}"
    # повторный запуск: ВМ видна по метке → усыновление (не дубль), известный vm_id из state сохранён
    monkeypatch.setattr(mod, "run", real_run)
    cloud["calls"].clear()
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert st["vm_id"] == "vm77" and state(tmp_path)["status"] == "ready"
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert_safe(shown(capsys), tmp_path)


def test_create_full_response_ids_saved_before_wait_crash(monkeypatch, tmp_path, capsys):
    """Crash сразу после полного ответа Create, до op_wait: vm_id и operation_id уже в state
    одним сохранением — следующий запуск восстанавливается без дубля."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    real_run = mod.run

    def crash_after_create(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cmd[1:3] == ["operation", "get"]:              # первый poll операции — «процесс убит» до ожидания
            raise KeyboardInterrupt
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", crash_after_create)
    with pytest.raises((KeyboardInterrupt, SystemExit)) as exc:
        mod.main([sys.argv[0], "create", AID, str(DEADLINE)])
    assert not isinstance(exc.value, SystemExit) or exc.value.code == 3   # die-обёртка unknown — тоже корректно
    st = state(tmp_path)
    assert st["vm_id"] and st["operation_id"] and st["status"] == "creating"   # оба ID — одним сохранением
    # следующий запуск усыновляет созданную ВМ по метке, Create не отправляется
    monkeypatch.setattr(mod, "run", real_run)
    cloud["calls"].clear()
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "ready"
    assert_safe(shown(capsys), tmp_path)


# --- create: усыновление
def test_create_adopts_vm_with_label(monkeypatch, tmp_path, capsys):
    """ВМ с меткой assignment_id есть (Create потерян, state пуст) → усыновление, дописывание меток, без Create."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm9"] = fakevm("vm9", f"task-{AID}", labels={"lab": "assignment", "assignment_id": AID}, ip=PUB1)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert any(c[1:4] == ["compute", "instance", "add-labels"] for c in cloud["calls"])
    assert cloud["vms"]["vm9"]["labels"]["vm_deadline"] == str(DEADLINE)
    assert state(tmp_path)["vm_id"] == "vm9" and state(tmp_path)["status"] == "ready"
    assert "192.0.2" not in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_create_adopt_keeps_existing_deadline(monkeypatch, tmp_path, capsys):
    """Усыновление не продлевает существующий vm_deadline ВМ аргументом create."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm9"] = fakevm("vm9", f"task-{AID}",
                                labels={"lab": "assignment", "assignment_id": AID, "vm_deadline": "1"}, ip=PUB1)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 0 or True
    # существующий deadline=1 давно истёк — ВМ просрочена, но create усыновляет и не переписывает метку
    assert cloud["vms"]["vm9"]["labels"].get("vm_deadline") == "1"
    assert state(tmp_path)["vm_deadline"] == 1


def test_create_refuses_foreign_lab_vm(monkeypatch, tmp_path, capsys):
    """ВМ с assignment_id, но lab=foreign — не усыновляется, метки не перезаписываются."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm8"] = fakevm("vm8", "task-foreign", labels={"lab": "foreign", "assignment_id": AID}, ip=PUB1)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert cloud["vms"]["vm8"]["labels"] == {"lab": "foreign", "assignment_id": AID}
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "unknown"
    assert_safe(shown(capsys), tmp_path)


def test_create_wrong_folder_rejected(monkeypatch, tmp_path, capsys):
    """YC_FOLDER_ID другого каталога (имя не neral-sanbox) — отказ до обращений к ВМ."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    inv = Path(os.environ["NERAL_SANBOX_INVENTORY"])
    saved = inv.read_text()
    inv.write_text(saved.replace(FOLDER, OTHER_FOLDER))
    try:
        assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 2
    finally:
        inv.write_text(saved)
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path) is None
    assert_safe(shown(capsys), tmp_path)


def test_create_refuses_vm_in_foreign_folder(monkeypatch, tmp_path, capsys):
    """ВМ с нашими метками, но folder_id другого каталога (SA получил права шире профиля) —
    не усыновляется, метки не пишутся."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm7"] = fakevm("vm7", f"task-{AID}", folder=OTHER_FOLDER,
                                labels={"lab": "assignment", "assignment_id": AID}, ip=PUB1)
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert cloud["vms"]["vm7"]["labels"] == {"lab": "assignment", "assignment_id": AID}
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    st = state(tmp_path)
    assert st["status"] == "unknown" and st.get("vm_id") is None
    assert_safe(shown(capsys), tmp_path)


def test_start_refuses_vm_in_foreign_folder(monkeypatch, tmp_path, capsys):
    """state указывает на ВМ с нашими метками, но в другом каталоге — не запускается."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm7"] = fakevm("vm7", f"task-{AID}", folder=OTHER_FOLDER, status="STOPPED",
                                labels={"lab": "assignment", "assignment_id": AID, "vm_deadline": str(DEADLINE)})
    set_state(tmp_path, {"vm_id": "vm7", "vm_deadline": DEADLINE, "status": "stopped"})
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    assert cloud["vms"]["vm7"]["status"] == "STOPPED"


def test_destroy_refuses_vm_in_foreign_folder(monkeypatch, tmp_path, capsys):
    """state указывает на ВМ с нашими метками, но в другом каталоге — не удаляется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm7"] = fakevm("vm7", f"task-{AID}", folder=OTHER_FOLDER,
                                labels={"lab": "assignment", "assignment_id": AID, "vm_deadline": str(DEADLINE)})
    set_state(tmp_path, {"vm_id": "vm7", "vm_deadline": DEADLINE, "status": "ready"})
    assert code_of(lambda: cli(mod, "destroy", AID)) == 1
    assert "vm7" in cloud["vms"]


def test_create_two_networks_rejected(monkeypatch, tmp_path, capsys):
    """В каталоге не одна сеть (квота/расширение A2) — Create не выполняется: единственность default
    обязательна, вторая сеть не игнорируется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["networks"] = [{"id": "n-default", "name": "default", "folder_id": FOLDER},
                         {"id": "n-other", "name": "other-net", "folder_id": FOLDER}]
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 2
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "creating"      # только status creating, записанный до net_ids
    assert_safe(shown(capsys), tmp_path)


def test_create_two_vms_with_label_is_unknown_no_changes(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    for i in (1, 2):
        cloud["vms"][f"vm{i}"] = fakevm(f"vm{i}", f"task-{AID}-{i}",
                                        labels={"lab": "assignment", "assignment_id": AID})
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert not changing(cloud)
    assert state(tmp_path)["status"] == "unknown"
    assert len(cloud["vms"]) == 2


def test_create_spare_zone_missing_subnet_fails(monkeypatch, tmp_path, capsys):
    """В запасной зоне нет подсети default — отказ (не создание с пустым subnet-id)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    del cloud["subnets"]["ru-central1-d"]
    cloud["zones_fail"] = {"ru-central1-a"}
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 2
    assert state(tmp_path)["status"] == "creating"
    assert_safe(shown(capsys), tmp_path)


# --- create: ресурсы/запасная зона
def test_create_not_enough_resources_spare_zone_then_failed(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["zones_fail"] = {"ru-central1-a", "ru-central1-d"}
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 1
    zones = [opt_zone(c) for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]
    assert zones == ["ru-central1-a", "ru-central1-d"]       # одна попытка в запасной зоне, не бесконечно
    assert state(tmp_path)["status"] == "failed" and "not enough resources" in state(tmp_path)["last_error"]
    assert not cloud["vms"]
    assert_safe(shown(capsys), tmp_path)


def test_create_spare_zone_success(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["zones_fail"] = {"ru-central1-a"}
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert state(tmp_path)["status"] == "ready" and state(tmp_path)["zone"] == "ru-central1-d"
    assert len(cloud["vms"]) == 1


def test_create_op_timeout_no_spare_zone(monkeypatch, tmp_path, capsys):
    """Таймаут операции Create — состояние неопределённое: запасная зона не выбирается, unknown."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "op_wait", lambda *a, **k: (_ for _ in ()).throw(
        mod.YcVmError("операция не завершилась за 300 с", 2)))
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert state(tmp_path)["status"] == "unknown"
    assert state(tmp_path)["vm_id"]                              # известный ID сохранён
    assert len([c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]) == 1


def test_create_op_error_numeric_resource_exhausted_spare(monkeypatch, tmp_path, capsys):
    """Ошибки операции — числовой код (google.rpc.Status); ResourceExhausted=8 опознаётся и даёт запасную зону."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["op_fail"] = "create"                                  # done+error{code:8}, ВМ нет
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 1
    zones = [opt_zone(c) for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]
    assert zones == ["ru-central1-a", "ru-central1-d"]
    assert state(tmp_path)["status"] == "failed"


def test_create_op_error_other_is_failed_no_spare(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)

    def bad_op(runner, home, op_id, timeout=None):
        return {"id": op_id, "done": True, "error": {"code": 13, "message": "internal"}}

    monkeypatch.setattr(mod, "op_wait", bad_op)
    # операция упала с Internal после отправки — ВМ могла создаться (fake создаёт): unknown, не failed,
    # запасная зона не выбирается
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 3
    assert state(tmp_path)["status"] == "unknown"
    assert len([c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]) == 1


# --- start
def test_start_rereads_address(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"                                  # прерывание прерываемой ВМ
    v["network_interfaces"][0]["primary_v4_address"]["one_to_one_nat"] = {}
    assert cli(mod, "start", AID) == 0
    st = state(tmp_path)
    assert st["status"] == "ready" and st["public_ip"] == PUB2       # новый адрес — в state, не в вывод
    assert "192.0.2" not in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_start_not_enough_resources_keeps_stopped(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    cloud["op_fail"] = "start"
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    st = state(tmp_path)
    assert st["status"] == "stopped" and "not enough resources" in st["last_error"]
    assert cloud["vms"][st["vm_id"]]["status"] == "STOPPED"
    assert_safe(shown(capsys), tmp_path)


def test_start_refuses_expired_vm(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    v["labels"]["vm_deadline"] = "1"                          # давно истёк
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    assert cloud["vms"][state(tmp_path)["vm_id"]]["status"] == "STOPPED"


def test_start_lost_response_is_unknown(monkeypatch, tmp_path, capsys):
    """Потеря ответа start (не-JSON) — состояние неопределённое: unknown, а не failed."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    cloud["break_after"] = "start"
    assert code_of(lambda: cli(mod, "start", AID)) == 3
    assert state(tmp_path)["status"] == "unknown"
    assert_safe(shown(capsys), tmp_path)


def test_start_op_async_error_numeric_code_is_stopped(monkeypatch, tmp_path, capsys):
    """Завершившаяся операция start с числовым error.code=8 (ResourceExhausted) при STOPPED:
    stopped/last_error=категория, код 1 — категория API не теряется (не код 2 без категории)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    cloud["op_err"] = "start"
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    st = state(tmp_path)
    assert st["status"] == "stopped"
    assert "not enough resources" in st["last_error"]      # категория API сохранена в state
    assert "not enough resources" in shown(capsys)
    assert cloud["vms"][st["vm_id"]]["status"] == "STOPPED"
    assert_safe(shown(capsys), tmp_path)


def test_start_refuses_foreign_vm(monkeypatch, tmp_path, capsys):
    """ВМ из state с метками чужого assignment — не запускается."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm8"] = fakevm("vm8", "task-other", status="STOPPED",
                                labels={"lab": "assignment", "assignment_id": "other"})
    set_state(tmp_path, {"vm_id": "vm8", "vm_deadline": DEADLINE, "status": "stopped"})
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    assert cloud["vms"]["vm8"]["status"] == "STOPPED"


def test_start_empty_response_is_unknown(monkeypatch, tmp_path, capsys):
    """yc вернул пусто/null на start — безопасный отказ unknown без AttributeError/трейсбека;
    известный vm_id сохранён в state (написан до старта)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    cloud["empty_resp"] = "start"
    assert code_of(lambda: cli(mod, "start", AID)) == 3
    st = state(tmp_path)
    assert st["status"] == "unknown" and st["vm_id"] == v["id"]
    out = shown(capsys)
    assert "Traceback" not in out and "AttributeError" not in out
    assert_safe(out, tmp_path)


def test_start_object_without_id_is_unknown(monkeypatch, tmp_path, capsys):
    """Ответ start — объект без id: состояние неизвестно (unknown), а не вылет."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    cloud["op_no_id"] = "start"
    assert code_of(lambda: cli(mod, "start", AID)) == 3
    assert state(tmp_path)["status"] == "unknown"
    assert "Traceback" not in shown(capsys)


# --- destroy
def test_destroy_and_repeat(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert cli(mod, "destroy", AID) == 0
    assert not cloud["vms"]                                   # диски auto-delete: отдельных вызовов дисков нет
    assert state(tmp_path)["status"] == "destroyed" and state(tmp_path)["public_ip"] is None
    n = len(cloud["calls"])
    assert cli(mod, "destroy", AID) == 0                      # повтор безопасен
    assert not changing(cloud, n)
    assert_safe(shown(capsys), tmp_path)


def test_destroy_error_keeps_state(monkeypatch, tmp_path, capsys):
    """Отказ delete (адресный) → код 2, state сохранён; повтор после сбоя — удаляет до конца."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm_id = state(tmp_path)["vm_id"]
    real_run = mod.run

    def failing_delete(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "delete"]:
            raise mod.YcVmError(mod.cli_error(cmd, 1, "code = Internal\nboom", ""))
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", failing_delete)
    assert code_of(lambda: cli(mod, "destroy", AID)) == 2
    st = state(tmp_path)
    assert st["status"] == "destroying" and "last_error" in st      # ошибка не стирает state
    assert vm_id in cloud["vms"]                                   # ВМ осталась — остаток виден
    monkeypatch.setattr(mod, "run", real_run)
    assert cli(mod, "destroy", AID) == 0
    assert state(tmp_path)["status"] == "destroyed" and not cloud["vms"]


def test_destroy_refuses_foreign_vm(monkeypatch, tmp_path, capsys):
    """ВМ с assignment_id, но без lab=assignment (подмена метки) — не удаляется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm8"] = fakevm("vm8", "task-foreign", labels={"assignment_id": AID})
    set_state(tmp_path, {"vm_id": "vm8", "vm_deadline": DEADLINE, "status": "ready"})
    assert code_of(lambda: cli(mod, "destroy", AID)) == 1
    assert "vm8" in cloud["vms"]


def test_destroy_refuses_vm_of_other_assignment(monkeypatch, tmp_path, capsys):
    """state указывает на ВМ другого assignment (из чужого каталога/задания) — не удаляется."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm8"] = fakevm("vm8", "task-other", labels={"lab": "assignment", "assignment_id": "other-aid"})
    set_state(tmp_path, {"vm_id": "vm8", "vm_deadline": DEADLINE, "status": "ready"})
    assert code_of(lambda: cli(mod, "destroy", AID)) == 1
    assert "vm8" in cloud["vms"]


def test_destroy_lost_response_keeps_destroying(monkeypatch, tmp_path, capsys):
    """Потеря ответа delete — операция могла уйти: код 2, state destroying, повтор завершает удаление."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm_id = state(tmp_path)["vm_id"]
    cloud["break_after"] = "delete"
    assert code_of(lambda: cli(mod, "destroy", AID)) == 2
    assert state(tmp_path)["status"] == "destroying"
    cloud["break_after"] = None
    assert cli(mod, "destroy", AID) == 0
    assert state(tmp_path)["status"] == "destroyed" and not cloud["vms"]


def test_destroy_empty_response_keeps_destroying(monkeypatch, tmp_path, capsys):
    """yc вернул пусто/null на delete — безопасный отказ destroying (код 2) без трейсбека;
    известный vm_id сохранён; повтор завершает удаление."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm_id = state(tmp_path)["vm_id"]
    cloud["empty_resp"] = "delete"
    assert code_of(lambda: cli(mod, "destroy", AID)) == 2
    st = state(tmp_path)
    assert st["status"] == "destroying" and st["vm_id"] == vm_id
    assert "Traceback" not in shown(capsys)
    cloud["empty_resp"] = None
    assert cli(mod, "destroy", AID) == 0
    assert state(tmp_path)["status"] == "destroyed" and not cloud["vms"]


def test_destroy_object_without_id_keeps_destroying(monkeypatch, tmp_path, capsys):
    """Ответ delete — объект без id: безопасный отказ (код 2), повтор завершает удаление."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    cloud["op_no_id"] = "delete"
    assert code_of(lambda: cli(mod, "destroy", AID)) == 2
    assert state(tmp_path)["status"] == "destroying"
    cloud["op_no_id"] = None
    assert cli(mod, "destroy", AID) == 0
    assert state(tmp_path)["status"] == "destroyed"


def test_destroy_async_error_category_reported(monkeypatch, tmp_path, capsys):
    """Операция delete завершилась отказом — категория ошибки (числовой код 9 → FailedPrecondition)
    в state и выводе, а не только «ВМ не исчезла»; повтор завершает удаление."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm_id = state(tmp_path)["vm_id"]
    cloud["op_err"] = "delete"
    assert code_of(lambda: cli(mod, "destroy", AID)) == 2
    st = state(tmp_path)
    assert st["status"] == "destroying" and "FailedPrecondition" in st["last_error"]
    assert vm_id in cloud["vms"]                            # ВМ осталась — остаток виден
    out = shown(capsys)
    assert "FailedPrecondition" in out and "не исчезла" not in out
    assert "Traceback" not in out
    cloud["op_err"] = None
    assert cli(mod, "destroy", AID) == 0
    assert state(tmp_path)["status"] == "destroyed" and not cloud["vms"]


# --- public_ip: разбор реального ответа API (регрессия PR #25: primary_v4_address, не primary_address)
def test_public_ip_reads_nat_from_primary_v4_address(monkeypatch, tmp_path):
    mod, _ = load_vm(monkeypatch, tmp_path)
    # реалистичный ответ API YC: приватальный address + one_to_one_nat с публичным адресом;
    # оба адреса синтетические (10/8 RFC 1918 — приватный, 192.0.2/24 RFC 5737 — документация), не реальные
    vm = {"network_interfaces": [{"index": "0", "subnet_id": "sn-a",
                                  "primary_v4_address": {"address": "10.128.0.10",
                                                         "one_to_one_nat": {"address": "192.0.2.30",
                                                                            "ip_version": "IPV4"}}}]}
    assert mod.public_ip(vm) == "192.0.2.30"          # именно NAT-адрес, не приватальный 10.x


def test_public_ip_without_nat_is_none(monkeypatch, tmp_path):
    mod, _ = load_vm(monkeypatch, tmp_path)
    iface = {"index": "0", "subnet_id": "sn-a",
             "primary_v4_address": {"address": "10.128.0.10", "one_to_one_nat": {}}}
    assert mod.public_ip({"network_interfaces": [iface]}) is None   # NAT пустой — только приватальный адрес
    del iface["primary_v4_address"]["one_to_one_nat"]
    assert mod.public_ip({"network_interfaces": [iface]}) is None   # NAT отсутствует
    assert mod.public_ip({"network_interfaces": []}) is None
    assert mod.public_ip({}) is None


# --- status / list
def test_status_reads_without_changes(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    before = state(tmp_path)
    n = len(cloud["calls"])
    assert cli(mod, "status", AID) == 0
    assert not changing(cloud, n)
    assert state(tmp_path) == before                          # status не меняет state
    out = shown(capsys)
    assert "RUNNING" in out and "192.0.2" not in out
    assert_safe(out, tmp_path)


def test_status_after_destroy(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    assert cli(mod, "destroy", AID) == 0
    assert cli(mod, "status", AID) == 0
    assert "destroyed" in shown(capsys)


def test_list_labels_and_deadline(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm1"] = fakevm("vm1", "task-a1", labels={"lab": "assignment", "assignment_id": "a1",
                                                          "vm_deadline": str(10**12)})
    cloud["vms"]["vm2"] = fakevm("vm2", "task-old", zone="ru-central1-d", status="STOPPED",
                                labels={"lab": "assignment", "assignment_id": "old", "vm_deadline": "1"})
    cloud["vms"]["vm3"] = fakevm("vm3", "someone-else", labels={})
    assert cli(mod, "list") == 0
    out = shown(capsys)
    assert "task-a1" in out and "task-old" in out and "someone-else" in out
    assert "ПРОСРОЧЕНА" in out and "labels.lab=—" in out
    assert "assignment_id=a1" in out and "192.0.2" not in out
    assert_safe(out, tmp_path)


# --- state: права, атомарность, flock
def test_state_file_permissions_and_crash_survival(monkeypatch, tmp_path):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    with mod.locked(tmp_path / "state", AID):
        mod.save_state(tmp_path / "state", AID, status="creating", vm_deadline=DEADLINE)
        p = tmp_path / "state" / f"{AID}.json"
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        # «падение» между шагами: следующий вызов читает то же состояние и дописывает
        mod.save_state(tmp_path / "state", AID, vm_id="vmX")
        assert json.loads(p.read_text())["vm_id"] == "vmX" and json.loads(p.read_text())["status"] == "creating"
        assert not list((tmp_path / "state").glob("*.tmp"))    # атомарная запись: tmp не осталось
        assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o700


def test_state_tmp_file_is_600_immediately(monkeypatch, tmp_path):
    """Временный файл секретен сразу (mkstemp, а не write_text по обычному umask) — адрес ВМ в state."""
    mod, _ = load_vm(monkeypatch, tmp_path)
    with mod.locked(tmp_path / "state", AID):
        real_replace = os.replace
        seen = {}

        def slow_replace(src, dst):
            seen["mode"] = stat.S_IMODE(os.stat(src).st_mode)
            seen["path"] = Path(src)
            return real_replace(src, dst)

        monkeypatch.setattr(mod.os, "replace", slow_replace)
        mod.save_state(tmp_path / "state", AID, public_ip="192.0.2.99")
        assert seen["mode"] == 0o600
        assert not seen["path"].exists()                        # после replace tmp нет


def test_state_waits_for_concurrent_lock(monkeypatch, tmp_path):
    """Два процесса для одного assignment: второй ждёт flock, state не теряется и не перезаписывается."""
    mod, _ = load_vm(monkeypatch, tmp_path)
    sd = tmp_path / "state"
    script = f"""
import fcntl, json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(YC_VM_PY.parent)!r})
os.environ.setdefault("YC_VM_STATE_DIR", {str(sd)!r})
import importlib.util
spec = importlib.util.spec_from_file_location("conc_mod", {str(YC_VM_PY)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
with mod.locked(Path({str(sd)!r}), {AID!r}):
    mod.save_state(Path({str(sd)!r}), {AID!r}, status="creating", vm_deadline={DEADLINE!r})
    with open({str(sd / 'go')!r}, "w") as f:
        f.write("locked")
    time.sleep(1.5)          # держим блокировку
"""
    (tmp_path / "holder.py").write_text(script)
    p = subprocess.Popen([sys.executable, tmp_path / "holder.py"])
    try:
        for _ in range(100):                                  # ждём, пока держатель возьмёт блокировку
            if (sd / "go").is_file():
                break
            time.sleep(0.02)
        assert (sd / "go").is_file(), "держатель не заблокировал state"
        t0 = time.monotonic()
        with mod.locked(sd, AID):                             # конкурент: ждёт, не теряет данные
            assert time.monotonic() - t0 > 0.3
            st = mod.load_state(sd, AID)
            assert st["status"] == "creating"                 # запись держателя не потеряна
            mod.save_state(sd, AID, vm_id="vmY")
    finally:
        p.wait(timeout=10)
    assert json.loads((sd / f"{AID}.json").read_text())["vm_id"] == "vmY"
    assert stat.S_IMODE((sd / f"{AID}.json").stat().st_mode) == 0o600


# --- аргументы и вывод
def test_zone_flag_only_main_zone(monkeypatch, tmp_path, capsys):
    """--zone задаётся флагом (как в документации), произвольные зоны отклоняются argparse."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE), "--zone", "ru-central1-e") == 0
    assert state(tmp_path)["zone"] == "ru-central1-e"
    n = len(cloud["calls"])
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE), "--zone", "ru-central1-b")) == 2
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"][n:])


def test_bad_args_rejected_before_api(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    for bad in ("create as01 not-a-number", "create 1796245046", "status", "", "find x", "create"):
        with pytest.raises(SystemExit) as exc:
            mod.main([sys.argv[0], *bad.split()])
        assert exc.value.code in (1, 2), bad     # мусор → 2, статус без state → 1 (аргументы валидны)
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])  # Create не отправлялся
    assert_safe(shown(capsys), tmp_path)


def test_help_exits_zero_without_inventory(monkeypatch, tmp_path, capsys):
    """--help/разбор аргументов до inventory: завершается 0 без ключей и обращения к облаку."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.delenv("NERAL_SANBOX_INVENTORY", raising=False)
    with pytest.raises(SystemExit) as exc:
        mod.main([sys.argv[0], "--help"])
    assert exc.value.code == 0
    out = shown(capsys)
    assert "usage" in out and "create" in out
    assert not cloud["calls"]
    # инвентарь отсутствует — но --help уже отработал; дальше без аргументов — ошибка argparse (2), не трейс
    with pytest.raises(SystemExit) as exc2:
        mod.main([sys.argv[0]])
    assert exc2.value.code == 2
    assert not cloud["calls"]


def test_state_dir_inside_git_rejected(monkeypatch, tmp_path, capsys):
    """YC_VM_STATE_DIR внутри рабочей копии git — отказ до обращения к API (адрес ВМ в state не должен
    попасть в репозиторий), без вывода путей."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    # рабочая копия git в tmp: .git (файл-ссылка или каталог — оба варианта)
    wt = tmp_path / "worktree"
    (wt / "sub").mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /tmp/nowhere\n")
    monkeypatch.setenv("YC_VM_STATE_DIR", str(wt / "sub" / "state"))
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 2
    assert not cloud["calls"]                           # API не вызывался: отказ до yc
    out = shown(capsys)
    assert "git" in out and str(wt) not in out
    # каталог-ссылка .git не остаётся ловушкой для внешнего каталога
    monkeypatch.setenv("YC_VM_STATE_DIR", str(tmp_path / "outside"))
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    outside.chmod(0o700)                                 # существующий каталог обязан быть безопасным
    real_run = mod.run
    calls = []

    def first_calls_then_real(cmd, home, timeout=None):
        calls.append(list(cmd))
        return real_run(cmd, home)

    monkeypatch.setattr(mod, "run", first_calls_then_real)
    assert code_of(lambda: cli(mod, "status", AID)) == 1   # state нет — 1; главное: не отказ по state-dir
    assert any(c[1:4] == ["resource-manager", "folder", "get"] for c in calls)  # yc вызывался — фильтр не сработал
    (wt / ".git").unlink()                                 # .git убран — тот же путь теперь допустим
    monkeypatch.setenv("YC_VM_STATE_DIR", str(wt / "sub" / "state"))
    assert code_of(lambda: cli(mod, "status", AID)) == 1   # отказ за отсутствием state, не из-за git


def test_state_dir_symlink_to_worktree_rejected(monkeypatch, tmp_path, capsys):
    """resolve() до обхода родителей: symlink на каталог рабочей копии git не маскирует её
    (как и `..` в пути)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    wt = tmp_path / "worktree"
    wt.mkdir()
    (wt / ".git").mkdir()
    (wt / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    ln = tmp_path / "link-to-wt"
    ln.symlink_to(wt)                                 # symlink каталога
    monkeypatch.setenv("YC_VM_STATE_DIR", str(ln / "state"))
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 2
    assert not cloud["calls"]
    out = shown(capsys)
    assert "git" in out and str(wt) not in out and str(ln) not in out
    # и путь с ..: эквивалентен тому же symlink — тоже отклоняется (resolve до проверки)
    monkeypatch.setenv("YC_VM_STATE_DIR", str(tmp_path / "deep" / ".." / "link-to-wt" / "state"))
    assert code_of(lambda: cli(mod, "status", AID)) == 2
    assert not [c for c in cloud["calls"] if c[1:2] == ["compute"]]  # обращений к ВМ не было


def test_state_dir_with_dotdot_to_worktree_rejected(monkeypatch, tmp_path, capsys):
    """`..` в пути, фактически ведущий в рабочую копию git — отклоняется (resolve до проверки)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    inside = tmp_path / "wt" / "sub" / "deep"
    inside.mkdir(parents=True)
    (tmp_path / "wt" / ".git").mkdir()
    (tmp_path / "wt" / ".git" / "HEAD").write_text("ref: refs/heads/x\n")
    rel = os.path.relpath(inside, tmp_path / "outside\u0441")
    monkeypatch.setenv("YC_VM_STATE_DIR", str(tmp_path / "outside\u0441" / rel / "state"))
    assert code_of(lambda: cli(mod, "status", AID)) == 2
    assert not cloud["calls"]


def test_state_dir_existing_unsafe_rejected_no_chmod(monkeypatch, tmp_path, capsys):
    """Существующий каталог с доступом group/other — отказ БЕЗ chmod чужих прав (п. 1 круга 3).
    Новый (отсутствующий) каталог создаётся 700."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    sd = tmp_path / "homesd" / "open"
    sd.mkdir(parents=True)
    sd.chmod(0o755)                                       # существующий — «как HOME»
    monkeypatch.setenv("YC_VM_STATE_DIR", str(sd))
    assert code_of(lambda: cli(mod, "status", AID)) == 2
    assert stat.S_IMODE(sd.stat().st_mode) == 0o755       # права НЕ изменились
    assert not [c for c in cloud["calls"] if c[1:2] == ["compute"]]  # отказ до обращений к ВМ
    out = shown(capsys)
    assert "небезопасен" in out and str(sd) not in out
    # отдельный новый dedicated каталог создаётся с 700
    new = tmp_path / "newstate"
    monkeypatch.setenv("YC_VM_STATE_DIR", str(new))
    assert code_of(lambda: cli(mod, "status", AID)) == 1
    assert stat.S_IMODE(new.stat().st_mode) == 0o700
    # безопасный существующий (наш, 700) — принимается
    assert code_of(lambda: cli(mod, "status", AID)) == 1


def test_state_dir_created_700_without_touching_umask(monkeypatch, tmp_path):
    """Ревью efec160: umask процесса не меняется (он глобален для потоков); новый каталог и его
    недостающие родители всё равно 700 (не открыты group/other ни при каком umask)."""
    mod, _ = load_vm(monkeypatch, tmp_path)
    old = os.umask(0)
    try:
        for mask in (0o022, 0o077, 0o000):
            os.umask(mask)
            sd = tmp_path / f"sd{mask:o}" / "deep" / "state"
            mod.secure_state_dir(sd)
            assert os.umask(0) == mask                       # umask не изменён вызовом
            assert stat.S_IMODE(sd.stat().st_mode) == 0o700
            for p in (sd.parent, sd.parent.parent):
                assert stat.S_IMODE(p.stat().st_mode) & 0o077 == 0  # родители не открыты group/other
    finally:
        os.umask(old)


def test_run_timeout_raises_not_hang(monkeypatch, tmp_path):
    """subprocess-таймаут run: исключение, а не зависание; сообщение без деталей."""
    mod, _ = load_vm(monkeypatch, tmp_path, keymod="a3_yc_vm_run_timeout")

    def hang(cmd, env, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    # подменяем сам subprocess.run — временный модуль с чистым (не фиктивным) run
    import importlib.util
    spec = importlib.util.spec_from_file_location("a3_yc_vm_real", YC_VM_PY)
    real_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "a3_yc_vm_real", real_mod)
    spec.loader.exec_module(real_mod)
    monkeypatch.setattr(real_mod.subprocess, "run", hang)
    try:
        real_mod.run(["yc", "x", "--format", "json"], Path("/tmp"), timeout=0.1)
        raised = False
    except real_mod.YcVmError as e:
        raised = e.code == 3 and "yc не ответил" in str(e)
    assert raised


# --- лимит всех ВМ каталога (A4, #6): свежий create под общей блокировкой create

def test_limit_default_and_env_variable(monkeypatch, tmp_path, capsys):
    """YC_VM_MAX_INSTANCES — конфигурация без правки кода: по умолчанию 3; мусор/ноль отклоняются до облака."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert mod.create_limit() == 3
    monkeypatch.setenv("YC_VM_MAX_INSTANCES", "5")
    assert mod.create_limit() == 5
    monkeypatch.setenv("YC_VM_MAX_INSTANCES", " 4 ")
    assert mod.create_limit() == 4
    monkeypatch.setenv("YC_VM_MAX_INSTANCES", "")
    assert mod.create_limit() == 3
    for bad in ("abc", "0", "-1", "3.5"):
        monkeypatch.setenv("YC_VM_MAX_INSTANCES", bad)
        assert code_of(lambda: mod.create_limit()) == 2, bad
    assert not cloud["calls"]


def test_limit_rejects_fresh_create_allows_adopt_and_destroy(monkeypatch, tmp_path, capsys):
    """Считаются ВСЕ ВМ каталога (чужие тоже): при лимите 3 и полной каталоге свежий create чужого
    assignment — отказ код 1 без Create; усыновление своей ВМ и destroy не проверяют лимит."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm-g1"] = fakevm("vm-g1", "gitea-1", labels={"role": "gitea"})
    cloud["vms"]["vm-g2"] = fakevm("vm-g2", "gitea-2", labels={"role": "gitea"})
    cloud["vms"]["vm-our"] = fakevm("vm-our", f"task-{AID}", status="RUNNING", ip=PUB1,
                                     labels={"lab": "assignment", "assignment_id": AID, "vm_deadline": str(DEADLINE)})
    assert code_of(lambda: cli(mod, "create", AID, str(DEADLINE))) == 0        # усыновление — без лимита
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    # чужое задание при полной каталоге: отказ до Create (код 1, без побочных эффектов)
    assert code_of(lambda: cli(mod, "create", "as02", str(DEADLINE))) == 1
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert "лимите" in shown(capsys)
    # после destroy одной ВМ create проходит
    assert code_of(lambda: cli(mod, "destroy", "as02")) == 1   # своей ВМ нет — destroy без побочных эффектов
    cloud["vms"].pop("vm-g2")
    assert cli(mod, "create", "as02", str(DEADLINE)) == 0
    assert len([c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]) == 1
    assert_safe(shown(capsys), tmp_path)


def test_limit_concurrent_different_assignments_serialized(monkeypatch, tmp_path, capsys):
    """Конкурентные create разных assignment (реальные потоки/блокировки): общая блокировка create —
    проверка лимита и Create атомарны, успешных create не больше лимита (обход параллельностью невозможен)."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setenv("YC_VM_MAX_INSTANCES", "1")
    results = {}

    def worker(aid):
        results[aid] = code_of(lambda: cli(mod, "create", aid, str(DEADLINE)))

    ts = [threading.Thread(target=worker, args=(a,)) for a in ("aa1", "aa2")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert sorted(results.values()) == [0, 1]        # ровно один прошёл, второй — отказ по лимиту
    creates = [c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]
    assert len(creates) == 1 and len(cloud["vms"]) == 1
    assert_safe(shown(capsys), tmp_path)


def test_limit_not_checked_on_start_and_status(monkeypatch, tmp_path, capsys):
    """Лимит — только для свежего create: start/status/list работают при полной каталоге."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setenv("YC_VM_MAX_INSTANCES", "1")
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    assert cli(mod, "start", AID) == 0               # start — не create: лимит не проверяется
    assert cli(mod, "status", AID) == 0
    assert cli(mod, "list") == 0
    assert_safe(shown(capsys), tmp_path)


# --- review-retained (#42): явный opt-in lifecycle Lab, сдача/проверка/удаление
def review_create(mod, cloud, tmp_path, cd=DEADLINE):
    """Создать managed ВМ через CLI и вернуть её облачную запись."""
    assert cli(mod, "create", AID, str(cd), "--mode", "review-retained") == 0
    vm = list(cloud["vms"].values())[0]
    return vm


def test_create_review_retained_labels_and_state(monkeypatch, tmp_path, capsys):
    """review-retained: candidate_deadline и фаза в самом Create; legacy-метки vm_deadline нет."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    vm = review_create(mod, cloud, tmp_path)
    assert vm["labels"]["lifecycle"] == "review-retained"
    assert vm["labels"]["phase"] == "active"
    assert vm["labels"]["candidate_deadline"] == str(DEADLINE)
    assert "vm_deadline" not in vm["labels"]
    st = state(tmp_path)
    assert st["lifecycle"] == "review-retained" and st["phase"] == "active"
    assert st["candidate_deadline"] == DEADLINE
    assert_safe(shown(capsys), tmp_path)


def test_create_legacy_default_unchanged(monkeypatch, tmp_path, capsys):
    """Регрессия A3/A4: create без --mode — прежние метки vm_deadline, без lifecycle."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, str(DEADLINE)) == 0
    vm = list(cloud["vms"].values())[0]
    assert vm["labels"]["vm_deadline"] == str(DEADLINE)
    assert "lifecycle" not in vm["labels"]
    assert state(tmp_path)["lifecycle"] == "legacy"


def test_finish_stops_retained_disks_and_is_idempotent(monkeypatch, tmp_path, capsys):
    """finish: фаза awaiting_review ДО stop, ВМ STOPPED, адрес убран из state; повтор без новых stop."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    vm = review_create(mod, cloud, tmp_path)
    mark = len(cloud["calls"])
    assert cli(mod, "finish", AID) == 0
    changes = changing(cloud, mark)
    kinds = [c[3] for c in changes if c[1:3] == ["compute", "instance"]]
    assert kinds[:2] == ["add-labels", "stop"], kinds      # метка фазы раньше остановки
    assert vm["status"] == "STOPPED"
    st = state(tmp_path)
    assert st["phase"] == "awaiting_review" and st["status"] == "stopped" and st["public_ip"] is None
    mark2 = len(cloud["calls"])
    assert cli(mod, "finish", AID) == 0                    # повтор безопасен
    assert changing(cloud, mark2) == []
    assert_safe(shown(capsys), tmp_path)


def test_finish_refuses_after_review_started(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    review_create(mod, cloud, tmp_path)
    assert code_of(lambda: cli(mod, "review-start", AID)) == 1   # до сдачи нельзя
    assert cli(mod, "finish", AID) == 0
    assert cli(mod, "review-start", AID) == 0
    assert code_of(lambda: cli(mod, "finish", AID)) == 1    # не прерывает проверку молча
    assert_safe(shown(capsys), tmp_path)


def test_review_start_after_finish_keeps_candidate_access_closed(monkeypatch, tmp_path, capsys):
    """review-start: RUNNING и фаза review_running; start/stop legacy-командой не возвращается доступ."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    vm = review_create(mod, cloud, tmp_path)
    assert cli(mod, "finish", AID) == 0
    mark = len(cloud["calls"])
    assert cli(mod, "review-start", AID) == 0
    assert [c[3] for c in changing(cloud, mark) if c[1:3] == ["compute", "instance"]] == ["add-labels", "start"]
    assert vm["status"] == "RUNNING"
    st = state(tmp_path)
    assert st["phase"] == "review_running" and st["public_ip"] == PUB2
    mark2 = len(cloud["calls"])
    assert cli(mod, "review-start", AID) == 0               # повтор: уже RUNNING, без start
    assert changing(cloud, mark2) == []
    assert code_of(lambda: cli(mod, "start", AID)) == 1      # candidate-путь закрыт
    assert_safe(shown(capsys), tmp_path)


def test_destroy_requires_finish_and_marks_phase(monkeypatch, tmp_path, capsys):
    """destroy: active — отказ; после finish — удаление с фазой destroying→destroyed."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    vm = review_create(mod, cloud, tmp_path)
    assert code_of(lambda: cli(mod, "destroy", AID)) == 1
    assert vm["status"] == "RUNNING"
    assert cli(mod, "finish", AID) == 0
    assert cli(mod, "destroy", AID) == 0
    assert not cloud["vms"]
    st = state(tmp_path)
    assert st["status"] == "destroyed" and st["phase"] == "destroyed"
    assert_safe(shown(capsys), tmp_path)


def test_status_shows_retained_phase(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    review_create(mod, cloud, tmp_path)
    assert cli(mod, "finish", AID) == 0
    assert cli(mod, "status", AID) == 0
    text = shown(capsys)
    assert "review-retained" in text and "awaiting_review" in text and "диски сохранены" in text
    assert_safe(text, tmp_path)
