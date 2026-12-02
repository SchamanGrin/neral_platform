"""Lifecycle ВМ заданий Sandbox (`e2e/stand/yc/yc_vm.py`) — без облака.

Фиктивный слой подменяет единственную точку запуска `yc` (`yc_vm.run`): разбирает аргументы CLI и держит каталог
в памяти (`cloud['calls']` — журнал запусков). Проверяется контракт #5 и опасные отказы:

- успешный `create` (в теле запроса: preemptible, task-vm, metadata-options с disabled, labels, без
  service-account-id) и повтор при `ready` — без изменяющих вызовов;
- потеря ответа Create: ВМ с меткой есть → усыновление и дописывание меток; ноль → `unknown` (код 3),
  Create не повторён; две и больше → `unknown`, ничего не удалено и не создано;
- `not enough resources` на Create → одна попытка в запасной зоне → `failed` (код 1);
- `start` после прерывания перечитывает адрес (новый адрес — в state, не в вывод); `not enough resources`
  на start → `stopped`; просроченная по vm_deadline ВМ не запускается;
- `destroy`: повтор безопасен, ошибка не стирает state, GET → 404 проверяется, ВМ без метки `lab=assignment`
  не удаляется;
- `status` не меняет state и не печатает адрес; `list` показывает метки и остаток до vm_deadline;
- state атомарен (600), переживает падение между шагами; вывод не содержит адресов, ID и путей.
"""

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
YC_VM_PY = HERE.parents[2] / "stand" / "yc" / "yc_vm.py"
FOLDER, CLOUD = "f1do-not-print", "c1do-not-print"
PUB1, PUB2 = "192.0.2.10", "192.0.2.20"          # фиктивные публичные адреса (RFC 5737) — не должны попасть в вывод
AID = "as01"


def load_vm(monkeypatch, tmp_path):
    """Модуль yc_vm.py с фиктивным yc. inventory.env и каталог state — во временном каталоге."""
    spec = importlib.util.spec_from_file_location("a3_yc_vm", YC_VM_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "a3_yc_vm", mod)
    spec.loader.exec_module(mod)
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
    cloud = {"seq": 100, "calls": [], "vms": {}, "ops": {}, "fail": None, "op_fail": None, "zones_fail": set()}

    def opt(a, name):
        return a[a.index(name) + 1] if name in a else None

    def labels(a):
        out = {}
        for kv in (opt(a, "--labels") or "").split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def mo(a):
        out = {}
        for kv in (opt(a, "--metadata-options") or "").split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def new_vm(a, name):
        cloud["seq"] += 1
        zone = opt(a, "--zone")
        return {"id": f"vm{cloud['seq']}", "name": name, "folder_id": FOLDER, "zone_id": zone,
                "status": "RUNNING", "created_at": "2026-12-02T12:00:00Z",
                "labels": labels(a), "boot_disk": {"auto_delete": True, "disk_id": f"d{cloud['seq']}"},
                "network_interfaces": [{"index": "0", "primary_address": {"one_to_one_nat": {"address": PUB1}}}]}

    def run(cmd, home):
        cloud["calls"].append(list(cmd))
        if cloud["fail"]:
            raise mod.YcVmError(mod.cli_error(cmd, 1, cloud["fail"], ""))
        assert cmd[0] == "yc" and cmd[-2:] == ["--format", "json"], cmd
        a = cmd[1:-2]
        if a[:2] == ["config", "set"]:
            return ""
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
            return json.dumps({"id": "img-ubuntu", "family": a[3]})
        if a[:3] == ["compute", "instance", "create"]:
            zone = opt(a, "--zone")
            if zone in cloud["zones_fail"]:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = ResourceExhausted\n…not enough resources", ""))
            cloud["seq"] += 1
            vm = new_vm(a, a[3])
            op = {"id": f"op{cloud['seq']}", "done": True, "metadata": {"instance_id": vm["id"]},
                  "response": vm}
            cloud["vms"][vm["id"]] = vm
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "start"]:
            v = cloud["vms"][opt(a, "--id")]
            if cloud["op_fail"] == "start":
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = ResourceExhausted\n…not enough resources", ""))
            v["status"] = "RUNNING"
            v["network_interfaces"][0]["primary_address"]["one_to_one_nat"]["address"] = PUB2
            op = {"id": f"op{cloud['seq'] + 1000}", "done": True}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "delete"]:
            cloud["vms"].pop(opt(a, "--id"))
            op = {"id": f"op{cloud['seq'] + 2000}", "done": True}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:2] == ["operation", "get"]:
            op = cloud["ops"].get(opt(a, "--id"))
            if op is None:
                raise mod.YcVmError(mod.cli_error(cmd, 1, "code = NotFound", ""))
            return json.dumps(op)
        raise AssertionError(f"неожиданный вызов yc: {a}")

    monkeypatch.setattr(mod, "run", run)
    return mod, cloud



def cli(mod, *argv):
    return mod.main([sys.argv[0], *argv])


def state(tmp_path, aid=AID):
    p = tmp_path / "state" / f"{aid}.json"
    return json.loads(p.read_text()) if p.is_file() else None


def changing(cloud, since=0):
    """Изменяющие вызовы после позиции since: всё, кроме list/get/config-set/operation-get/add-labels."""
    return [c for c in cloud["calls"][since:]
            if not (c[1:3] == ["config", "set"] or (len(c) > 3 and c[3] in ("list", "get", "get-latest-from-family")))]


def shown(capsys) -> str:
    c = capsys.readouterr()
    return c.out + c.err


def assert_safe(text, tmp_path):
    for s in (PUB1, PUB2, FOLDER, CLOUD, str(tmp_path)):
        assert s not in text, f"в вывод попали данные окружения: {s!r}"


def code_of(fn):
    try:
        fn()
        return 0
    except SystemExit as e:
        return e.code


# --- create
def test_create_success_and_idempotent(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, "1796245046") == 0
    vm = next(iter(cloud["vms"].values()))
    st = state(tmp_path)
    assert st["status"] == "ready" and st["vm_id"] == vm["id"] and st["public_ip"] == PUB1
    assert st["image_id"] == "img-ubuntu" and st["operation_id"] and st["vm_deadline"] == 1796245046
    create_call = next(c for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"])
    s = " ".join(create_call)
    assert "--preemptible" in create_call
    assert "security-group-ids=task-vm" in s and "nat-ip-version=ipv4" in s
    assert "--metadata-options" in create_call
    mo = dict(kv.split("=", 1) for kv in create_call[create_call.index("--metadata-options") + 1].split(","))
    assert mo == {"gce-http-token": "disabled", "aws-v1-http-token": "disabled",
                  "aws-v2-http-token": "disabled", "gce-http-endpoint": "enabled"}
    lab = dict(kv.split("=", 1) for kv in create_call[create_call.index("--labels") + 1].split(","))
    assert lab == {"lab": "assignment", "assignment_id": AID, "vm_deadline": "1796245046"}
    assert "service-account-id" not in s and "service-account-name" not in s
    assert "auto-delete=true" in s and "network-ssd" in s and "size=40" in s
    # повтор при ready — без изменяющих вызовов
    n = len(cloud["calls"])
    assert cli(mod, "create", AID, "1796245046") == 0
    assert not changing(cloud, n)
    assert shown(capsys) == f"{AID}: ВМ готова (зона ru-central1-a)\n{AID}: уже ready — без действий\n"
    assert_safe(shown(capsys), tmp_path)


def test_create_adopts_vm_with_label(monkeypatch, tmp_path, capsys):
    """ВМ с меткой assignment_id есть (Create потерян, state пуст) → усыновление, дописывание меток, без Create."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm9"] = {"id": "vm9", "name": f"task-{AID}", "zone_id": "ru-central1-a", "status": "RUNNING",
                           "created_at": "2026-12-02T12:00:00Z", "labels": {"lab": "assignment", "assignment_id": AID},
                           "network_interfaces": [{"primary_address": {"one_to_one_nat": {"address": PUB1}}}]}
    assert cli(mod, "create", AID, "1796245046") == 0
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert any(c[1:4] == ["compute", "instance", "add-labels"] for c in cloud["calls"])
    assert cloud["vms"]["vm9"]["labels"]["vm_deadline"] == "1796245046"
    assert state(tmp_path)["vm_id"] == "vm9" and state(tmp_path)["status"] == "ready"
    assert "усыновлена" in shown(capsys)
    assert "192.0.2" not in shown(capsys)


def test_create_lost_response_no_vm_is_unknown(monkeypatch, tmp_path, capsys):
    """Ответ Create потерян, ВМ с меткой нет → unknown (код 3), Create не повторён."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    # имитируем обрыв: state creating без vm_id, как после падения до записи operation_id
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / f"{AID}.json").write_text(json.dumps({"status": "creating", "name": f"task-{AID}",
                                                                 "vm_deadline": 1796245046}))
    assert code_of(lambda: cli(mod, "create", AID, "1796245046")) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "unknown"
    assert_safe(shown(capsys), tmp_path)


def test_create_two_vms_with_label_is_unknown_no_changes(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    for i in (1, 2):
        cloud["vms"][f"vm{i}"] = {"id": f"vm{i}", "name": f"task-{AID}-{i}", "zone_id": "ru-central1-a",
                                  "status": "RUNNING", "labels": {"lab": "assignment", "assignment_id": AID},
                                  "network_interfaces": []}
    assert code_of(lambda: cli(mod, "create", AID, "1796245046")) == 3
    assert not changing(cloud)
    assert state(tmp_path)["status"] == "unknown"
    assert len(cloud["vms"]) == 2


def test_create_not_enough_resources_spare_zone_then_failed(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["zones_fail"] = {"ru-central1-a", "ru-central1-d"}
    assert code_of(lambda: cli(mod, "create", AID, "1796245046")) == 1
    zones = [opt_zone(c) for c in cloud["calls"] if c[1:4] == ["compute", "instance", "create"]]
    assert zones == ["ru-central1-a", "ru-central1-d"]       # одна попытка в запасной зоне, не бесконечно
    assert state(tmp_path)["status"] == "failed" and "not enough resources" in state(tmp_path)["last_error"]
    assert not cloud["vms"]
    assert_safe(shown(capsys), tmp_path)


def opt_zone(c):
    return c[c.index("--zone") + 1] if "--zone" in c else None


def test_create_spare_zone_success(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["zones_fail"] = {"ru-central1-a"}
    assert cli(mod, "create", AID, "1796245046") == 0
    assert state(tmp_path)["status"] == "ready" and state(tmp_path)["zone"] == "ru-central1-d"
    assert len(cloud["vms"]) == 1


def test_create_state_vm_id_no_vm_is_unknown(monkeypatch, tmp_path, capsys):
    """state с vm_id, ВМ по метке нет и GET 404 → unknown, Create не повторяем."""
    mod, cloud = load_vm(monkeypatch, tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / f"{AID}.json").write_text(json.dumps({"status": "ready", "vm_id": "vm7",
                                                                 "vm_deadline": 1796245046}))
    assert code_of(lambda: cli(mod, "create", AID, "1796245046")) == 3
    assert not any(c[1:4] == ["compute", "instance", "create"] for c in cloud["calls"])
    assert state(tmp_path)["status"] == "unknown"


# --- start
def test_start_rereads_address(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setattr(mod.time, "time", lambda: 10**9)      # deadline 1796245046 — в будущем
    assert cli(mod, "create", AID, "1796245046") == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"                                  # прерывание прерываемой ВМ
    v["network_interfaces"][0]["primary_address"]["one_to_one_nat"] = {}
    assert cli(mod, "start", AID) == 0
    st = state(tmp_path)
    assert st["status"] == "ready" and st["public_ip"] == PUB2       # новый адрес — в state, не в вывод
    assert "192.0.2" not in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_start_not_enough_resources_keeps_stopped(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    monkeypatch.setattr(mod.time, "time", lambda: 10**9)
    assert cli(mod, "create", AID, "1796245046") == 0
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
    assert cli(mod, "create", AID, "1796245046") == 0
    v = next(iter(cloud["vms"].values()))
    v["status"] = "STOPPED"
    v["labels"]["vm_deadline"] = "1"                          # давно истёк
    assert code_of(lambda: cli(mod, "start", AID)) == 1
    assert cloud["vms"][state(tmp_path)["vm_id"]]["status"] == "STOPPED"


# --- destroy
def test_destroy_and_repeat(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, "1796245046") == 0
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
    assert cli(mod, "create", AID, "1796245046") == 0
    vm_id = state(tmp_path)["vm_id"]
    real_run = mod.run

    def failing_delete(cmd, home):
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
    cloud["vms"]["vm8"] = {"id": "vm8", "name": "task-foreign", "zone_id": "ru-central1-a", "status": "RUNNING",
                           "labels": {"assignment_id": AID}, "network_interfaces": []}
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / f"{AID}.json").write_text(json.dumps({"vm_id": "vm8", "vm_deadline": 1796245046}))
    assert code_of(lambda: cli(mod, "destroy", AID)) == 1
    assert "vm8" in cloud["vms"]


# --- status / list
def test_status_reads_without_changes(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    assert cli(mod, "create", AID, "1796245046") == 0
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
    assert cli(mod, "create", AID, "1796245046") == 0
    assert cli(mod, "destroy", AID) == 0
    assert cli(mod, "status", AID) == 0
    assert "destroyed" in shown(capsys)


def test_list_labels_and_deadline(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    cloud["vms"]["vm1"] = {"id": "vm1", "name": "task-a1", "zone_id": "ru-central1-a", "status": "RUNNING",
                           "labels": {"lab": "assignment", "assignment_id": "a1", "vm_deadline": str(10**12)},
                           "network_interfaces": []}
    cloud["vms"]["vm2"] = {"id": "vm2", "name": "task-old", "zone_id": "ru-central1-d", "status": "STOPPED",
                           "labels": {"lab": "assignment", "assignment_id": "old", "vm_deadline": "1"},
                           "network_interfaces": []}
    cloud["vms"]["vm3"] = {"id": "vm3", "name": "someone-else", "zone_id": "ru-central1-a", "status": "RUNNING",
                           "labels": {}, "network_interfaces": []}
    assert cli(mod, "list") == 0
    out = shown(capsys)
    assert "task-a1" in out and "task-old" in out and "someone-else" in out
    assert "ПРОСРОЧЕНА" in out and "labels.lab=—" in out
    assert "assignment_id=a1" in out and "192.0.2" not in out
    assert_safe(out, tmp_path)


# --- state
def test_state_file_permissions_and_crash_survival(monkeypatch, tmp_path):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    (tmp_path / "state").mkdir()
    p = tmp_path / "state" / f"{AID}.json"
    p.write_text(json.dumps({"status": "creating", "vm_deadline": 1796245046}))
    p.chmod(0o600)
    # «падение» между шагами: следующий вызов читает то же состояние
    mod.save_state(tmp_path / "state", AID, vm_id="vmX")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert json.loads(p.read_text())["vm_id"] == "vmX" and json.loads(p.read_text())["status"] == "creating"
    # атомарная запись: tmp-файла не осталось
    assert not list((tmp_path / "state").glob("*.tmp"))


def test_bad_args_rejected_before_api(monkeypatch, tmp_path, capsys):
    mod, cloud = load_vm(monkeypatch, tmp_path)
    for bad in (["create", "a/b", "1796245046"], ["create", AID, "not-a-number"], ["create", "", "1796245046"]):
        assert code_of(lambda: cli(mod, *bad)) == 2
    assert not cloud["calls"]                                  # до yc не дошло
    assert_safe(shown(capsys), tmp_path)
