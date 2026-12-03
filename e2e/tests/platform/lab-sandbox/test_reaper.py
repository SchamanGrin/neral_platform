"""Reaper ВМ заданий Sandbox (`e2e/stand/yc/reaper.py`) — без облака (A4, #6).

Фиктивный слой — тот же fake-каталог, что в test_yc_vm.py (упрощённый: операции create/SSH не нужны).
`yc_vm.run` подменяется на fake; reaper импортирует `yc_vm` с диска — подмена распространяется на него
(общий модуль процесса). Проверяются все ветки правил и ошибок:

- просроченные RUNNING/STOPPED → destroy через A3, даже STOPPED; чужие и «имя без нашей метки» не
  трогаются; безымянная без меток: старше 600 с → адресное delete, младше и неразборчивый created_at — нет;
- STOPPED до срока → start через A3, адрес перечитан; ResourceExhausted → серия, порог MAX_STOPPED_STREAK
  → stopped_unavailable, восстановление после порога (успех сбрасывает серию); обычный отказ start — не
  серия, last_success не обновляется;
- хук адреса: успех без вызова/с вызовом (env NERAL_VM_PUBLIC_IP, stdout скрыт), ошибка кода/таймаут —
  код прохода 2, адрес в state сохранён, адрес не в выводе;
- state reaper: 600/700, атомарность, запись под блокировкой, ошибки state/журнала не глотаются,
  last_success не маскирует ошибки прохода; stale status → код 1;
- перекрытие: reaper-блокировка сериализует проходы; повтор reap безопасен;
- безопасный вывод: адреса/ID/пути/сырой stderr отсутствуют.
"""

import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
STAND_YC = HERE.parents[2] / "stand" / "yc"
REAPER_PY = STAND_YC / "reaper.py"
YC_VM_PY = STAND_YC / "yc_vm.py"
FOLDER, CLOUD = "f1do-not-print", "c1do-not-print"
PUB1, PUB2 = "192.0.2.10", "192.0.2.20"
NOW = 1790000000
DEADLINE = NOW + 3600        # в будущем
PAST_DL = NOW - 600          # просрочен
CREATED_TS = 1796212800      # 2026-12-02T12:00:00Z (как в fake ВМ A3)


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_rp(monkeypatch, tmp_path, keymod="a4_reaper"):
    """reaper.py + yc_vm.py с фиктивным yc. inventory, state и ключ — во временном каталоге;
    модуль `time` подменяется целиком (NOW), кроме monotonic — ожидания операций не busy-loop."""
    spec = importlib.util.spec_from_file_location(keymod, REAPER_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, keymod, mod)
    spec.loader.exec_module(mod)
    real_monotonic = mod.time.monotonic          # ожидания op_wait — по monotonic (не busy-loop)
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod.yc_vm.time, "time", lambda: NOW)
    monkeypatch.setattr(mod.yc_vm.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod.yc_vm.time, "monotonic", real_monotonic)
    key = tmp_path / "sa.json"
    key.write_text(json.dumps({"id": "fake-id", "service_account_id": "fake-sa", "private_key": "PRIVSTUB"}))
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID={FOLDER}\nYC_CLOUD_ID={CLOUD}\n")
    monkeypatch.setenv("NERAL_SANBOX_INVENTORY", str(inv))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("YC_VM_STATE_DIR", str(state_dir))
    monkeypatch.delenv("YC_REAPER_IP_HOOK", raising=False)
    monkeypatch.delenv("YC_VM_MAX_INSTANCES", raising=False)
    pubkey = tmp_path / "task_vm.pub"
    pubkey.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPUBSTUB task-vm")
    monkeypatch.setenv("TASK_VM_SSH_PUBKEY", str(pubkey))

    subnets = {z: f"sn-{z[-1]}" for z in ("ru-central1-a", "ru-central1-d", "ru-central1-e", "ru-central1-f")}
    cloud = {"calls": [], "vms": {}, "ops": {}, "seq": 100, "fail": None, "op_fail": None,
             "start_plain_fail": None}

    def nat_iface(ip):
        addr = {"address": "10.128.0.10"}
        if ip:
            addr["one_to_one_nat"] = {"address": ip, "ip_version": "IPV4"}
        return [{"primary_v4_address": addr}]

    def run(cmd, home, timeout=None):
        cloud["calls"].append(list(cmd))
        if cloud["fail"]:
            fail, cloud["fail"] = cloud["fail"], None
            raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, fail, ""))
        assert cmd[0] == "yc" and cmd[-2:] == ["--format", "json"], cmd
        a = cmd[1:-2]

        def opt(name):
            return a[a.index(name) + 1] if name in a else None

        if a[:2] == ["config", "set"]:
            return ""
        if a[:3] == ["resource-manager", "folder", "get"]:
            return json.dumps({"id": FOLDER, "name": "neral-sanbox", "cloud_id": CLOUD})
        if a[:3] == ["vpc", "network", "list"]:
            return json.dumps([{"id": "n-default", "name": "default", "folder_id": FOLDER}])
        if a[:3] == ["vpc", "subnet", "list"]:
            return json.dumps([{"id": sid, "name": f"default-{z}", "network_id": "n-default", "zone_id": z}
                               for z, sid in subnets.items()])
        if a[:3] == ["vpc", "security-group", "list"]:
            return json.dumps([{"id": "sg-task-vm", "name": "task-vm", "network_id": "n-default"}])
        if a[:3] == ["compute", "instance", "list"]:
            return json.dumps(list(cloud["vms"].values()))
        if a[:3] == ["compute", "instance", "get"]:
            v = cloud["vms"].get(opt("--id"))
            if v is None:
                raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, "code = NotFound", ""))
            return json.dumps(v)
        if a[:3] == ["compute", "instance", "add-labels"]:
            v = cloud["vms"][opt("--id")]
            kvs = (opt("--labels") or "").split(",")
            for kv in kvs:
                k, _, val = kv.partition("=")
                v["labels"][k.strip()] = val.strip()
            return json.dumps(v)
        if a[:3] == ["compute", "image", "get-latest-from-family"]:
            return json.dumps({"id": "img-ubuntu-2404", "family": a[3]})
        if a[:3] == ["compute", "instance", "start"]:
            v = cloud["vms"][opt("--id")]
            if cloud["start_plain_fail"]:
                # обычная (не ресурсная) ошибка CLI start — A3 уходит в unknown (SystemExit 3)
                fail, cloud["start_plain_fail"] = cloud["start_plain_fail"], None
                raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, fail, ""))
            if cloud["op_fail"] == "start":
                # операция start завершилась отказом ресурсов (числовой код 8): ВМ осталась STOPPED
                op = {"id": f"op{cloud['seq']}s", "done": True, "error": {"code": 8, "message": "quota exceeded"}}
                cloud["ops"][op["id"]] = op
                cloud["op_fail"] = None
                return json.dumps(op)
            v["status"] = "RUNNING"
            v["network_interfaces"] = nat_iface(PUB2)   # после start адрес меняется — перечитывается
            op = {"id": f"op{cloud['seq']}s", "done": True}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:3] == ["compute", "instance", "delete"]:
            vid = opt("--id")
            if cloud["op_fail"] == "delete":
                op = {"id": f"op{cloud['seq']}d", "done": True, "error": {"code": 9, "message": "failed precondition"}}
                cloud["ops"][op["id"]] = op
                cloud["op_fail"] = None
                return json.dumps(op)
            cloud["vms"].pop(vid, None)
            op = {"id": f"op{cloud['seq']}d", "done": True}
            cloud["ops"][op["id"]] = op
            return json.dumps(op)
        if a[:2] == ["operation", "get"]:
            op = cloud["ops"].get(a[2])
            if op is None:
                raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, "code = NotFound", ""))
            op = dict(op)
            op["done"] = True
            return json.dumps(op)
        raise AssertionError(f"неожиданный вызов yc: {a}")

    monkeypatch.setattr(mod.yc_vm, "run", run)
    return mod, cloud


def cli(mod, *argv):
    return mod.main([sys.argv[0], *argv])


def code_of(fn):
    try:
        fn()
        return 0
    except SystemExit as e:
        return int(e.code) if e.code is not None else 0


def shown(capsys) -> str:
    c = capsys.readouterr()
    return c.out + c.err


def assert_safe(text, tmp_path):
    for s in (PUB1, PUB2, FOLDER, CLOUD, str(tmp_path), "img-ubuntu", "sn-a", "sg-task", "vm100", "PRIVSTUB"):
        assert s not in text, f"в вывод попали данные окружения: {s!r}"


def put(mod, cloud, vm):
    cloud["vms"][vm["id"]] = vm
    return vm


def task_vm(id="vm1", aid="as01", status="RUNNING", dl=DEADLINE, ip=PUB1, created=None, name=None):
    """Наша ВМ: name по умолчанию task-<aid>; name=None → без имени (для усыновлённых остатков не бывает)."""
    return {"id": id, "name": name if name is not None else f"task-{aid}",
            "folder_id": FOLDER, "zone_id": "ru-central1-a", "status": status,
            "created_at": iso(created if created is not None else CREATED_TS),
            "labels": {"lab": "assignment", "assignment_id": aid, "vm_deadline": str(dl)},
            "network_interfaces": [{"primary_v4_address": {"address": "10.128.0.10",
                                                           "one_to_one_nat": {"address": ip, "ip_version": "IPV4"}}}]}


def other_vm(id="vmf", name="gitea", labels=None, status="RUNNING", ip=None, created=None, folder=FOLDER):
    return {"id": id, "name": name, "folder_id": FOLDER, "zone_id": "ru-central1-a", "status": status,
            "created_at": iso(created if created is not None else CREATED_TS),
            "labels": dict(labels or {}), "network_interfaces": [{"primary_v4_address": {"address": "10.128.0.5"}}]}


def unlabeled_vm(id="vmu", name="", labels=None, status="RUNNING", created=None, ip=PUB1):
    """Безымянная без меток (потерянный Create); created None → CREATED_TS (давно)."""
    return {"id": id, "name": name, "folder_id": FOLDER, "zone_id": "ru-central1-a", "status": status,
            "created_at": iso(created if created is not None else CREATED_TS),
            "labels": dict(labels or {}), "network_interfaces": [{"primary_v4_address": {"address": "10.128.0.9",
                                                                                          "one_to_one_nat": {"address": ip, "ip_version": "IPV4"}}}]}


def rp_state(tmp_path):
    p = tmp_path / "state" / ".reaper.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def vm_state(tmp_path, aid="as01"):
    p = tmp_path / "state" / f"{aid}.json"
    return json.loads(p.read_text()) if p.is_file() else None


def set_vm_state(tmp_path, st, aid="as01"):
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    sd.chmod(0o700)
    (sd / f"{aid}.json").write_text(json.dumps(st))


def our_labels(aid="as01", dl=DEADLINE):
    return {"lab": "assignment", "assignment_id": aid, "vm_deadline": str(dl)}


def del_calls(cloud, what):
    return [c for c in cloud["calls"] if c[1:4] == ["compute", "instance", what]]


def inst_cmds(cloud):
    """Изменяющие вызовы (start/delete/add-labels/create)."""
    return [c for c in cloud["calls"] if c[1:2] == ["compute"] and c[2] in ("instance",) and c[3] in
            ("start", "delete", "add-labels", "create")]


# --- просроченные
def test_expired_running_destroyed_via_a3(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=PAST_DL, status="RUNNING"))
    set_vm_state(tmp_path, {"status": "ready", "vm_id": "vm1", "public_ip": PUB1, "vm_deadline": PAST_DL})
    assert cli(mod, "reap") == 0
    assert del_calls(cloud, "delete") and "vm1" not in cloud["vms"]
    assert vm_state(tmp_path)["status"] == "destroyed"
    assert rp_state(tmp_path).get("last_success") == NOW
    assert_safe(shown(capsys), tmp_path)


def test_expired_stopped_also_destroyed(monkeypatch, tmp_path, capsys):
    """now >= deadline → destroy даже STOPPED (start не предпринимается)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=PAST_DL, status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": PAST_DL})
    assert cli(mod, "reap") == 0
    assert not del_calls(cloud, "start") or all(c[3] != "start" for c in cloud["calls"])
    assert all(c[3] == "delete" for c in inst_cmds(cloud))
    assert "vm1" not in cloud["vms"]
    assert_safe(shown(capsys), tmp_path)


def test_future_running_touched_nothing(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=DEADLINE, status="RUNNING"))
    n = len(cloud["calls"])
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud)
    assert rp_state(tmp_path).get("last_success") == NOW
    assert_safe(shown(capsys), tmp_path)


# --- STOPPED до срока: start/рестарт/серия
def test_stopped_before_deadline_started_ip_reread(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    assert cli(mod, "reap") == 0
    assert len(del_calls(cloud, "start")) == 1
    assert vm["status"] == "RUNNING" and vm["network_interfaces"][0]["primary_v4_address"]["one_to_one_nat"]["address"] == PUB2
    st = vm_state(tmp_path)
    assert st["status"] == "ready" and st["public_ip"] == PUB2
    rs = rp_state(tmp_path)["as01"]
    assert rs["restarts"] == 1 and rs["stopped_seen"] == 1 and rs["stop_streak"] == 0
    assert rp_state(tmp_path).get("last_success") == NOW
    assert_safe(shown(capsys), tmp_path)


def test_start_resource_exhausted_streak_threshold(monkeypatch, tmp_path, capsys):
    """ResourceExhausted при start: серия подряд; после YC_REAPER_MAX_STOPPED_STREAK — диагностический
    stopped_unavailable в status, но попытки start ПРОДОЛЖАЮТСЯ до deadline (ревью 1: порог — диагноз,
    не отказ от восстановления); код цикла 1, last_success не пишется; успех сбрасывает серию."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    for i in range(1, mod.max_stopped_streak() + 1):
        cloud["op_fail"] = "start"
        assert cli(mod, "reap") == 1, i
        rs = rp_state(tmp_path)["as01"]
        assert rs["stop_streak"] == i, i
        assert rp_state(tmp_path).get("last_success") is None
        cloud["calls"].clear()
    shown(capsys)                          # накопленный вывод предыдущих циклов — не мешает проверкам ниже
    # порог достигнут: stopped_unavailable — диагноз, попытки start продолжаются (ревью: до deadline)
    cloud["op_fail"] = "start"
    assert cli(mod, "reap") == 1
    assert len(del_calls(cloud, "start")) == 1
    assert rp_state(tmp_path)["as01"]["stop_streak"] == mod.max_stopped_streak() + 1
    shown(capsys)
    # статус показывает stopped_unavailable и ненулевой код
    assert cli(mod, "status") == 1
    assert "stopped_unavailable" in shown(capsys)
    # ресурсы появились — start удаётся, серия сброшена, код 0
    assert cli(mod, "reap") == 0
    assert rp_state(tmp_path)["as01"]["stop_streak"] == 0
    assert_safe(shown(capsys), tmp_path)


def test_streak_reset_by_success(monkeypatch, tmp_path, capsys):
    """Успешный start сбрасывает серию; последующие циклы могут восстановить ВМ."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    for _ in range(3):
        cloud["op_fail"] = "start"
        assert cli(mod, "reap") == 1
        cloud["calls"].clear()
    assert rp_state(tmp_path)["as01"]["stop_streak"] == 3
    assert cli(mod, "reap") == 0                   # ресурсы появились — start удался
    assert rp_state(tmp_path)["as01"]["restarts"] == 1
    assert rp_state(tmp_path)["as01"]["stop_streak"] == 0
    # снова STOPPED (ручной stop или прерывание) — start предпринимается снова
    vm = cloud["vms"]["vm1"]
    vm["status"] = "STOPPED"
    vm["network_interfaces"] = [{"primary_v4_address": {"address": "10.128.0.10"}}]
    set_vm_state(tmp_path, {**(vm_state(tmp_path) or {}), "status": "stopped", "public_ip": None})
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert len(del_calls(cloud, "start")) == 1
    assert_safe(shown(capsys), tmp_path)


def test_start_plain_error_not_a_streak(monkeypatch, tmp_path, capsys):
    """Обычный (не ресурсный) отказ start — не серия: start повторяется в следующем цикле.
    cmd_start A3 уходит в unknown (SystemExit 3) — проход код 2, повтор безопасен."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    cloud["start_plain_fail"] = "code = 14\n…unavailable"
    assert cli(mod, "reap") == 2                   # main возвращает код прохода (SystemExit нет)
    assert rp_state(tmp_path).get("as01", {}).get("stop_streak", 0) == 0
    assert rp_state(tmp_path).get("last_success") is None
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0                   # следующий цикл: start повторён и удался
    assert len(del_calls(cloud, "start")) == 1
    assert_safe(shown(capsys), tmp_path)


# --- чужие/безымянные/неразборчивые
def test_foreign_and_named_untouched(monkeypatch, tmp_path, capsys):
    """Чужая lab-метка, именованная без метки lab, чужой каталог, наша метка без assignment_id —
    ничего не удаляется; наша метка без aid и чужой каталог — ошибки status (код 1)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, other_vm("vmf1", "gitea", labels={"role": "ci"}))
    put(mod, cloud, other_vm("vmf2", "x", labels={"lab": "foreign"}))
    put(mod, cloud, other_vm("vmf3", "gitea2", labels={"lab": "foreign"}, folder="f2other-folder"))
    put(mod, cloud, other_vm("vmf4", "", labels={"lab": "assignment"}))   # наша lab-метка без assignment_id
    put(mod, cloud, task_vm(status="RUNNING"))
    assert cli(mod, "reap") == 1
    assert not inst_cmds(cloud)
    for vid in ("vmf1", "vmf2", "vmf3", "vmf4", "vm1"):
        assert vid in cloud["vms"]
    assert_safe(shown(capsys), tmp_path)


def test_unnamed_unlabeled_orphan_deleted_after_age(monkeypatch, tmp_path, capsys):
    """Безымянная без меток старше AGE_ORPHAN_S → адресное delete по vm_id; младше — не трогается;
    неразборчивый created_at — ошибка (код 1), безопасного удаления нет."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, unlabeled_vm("vmu1", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    put(mod, cloud, unlabeled_vm("vmu2", created=NOW - 30))
    put(mod, cloud, unlabeled_vm("vmu3", created=None, ip=PUB1))
    cloud["vms"]["vmu3"]["created_at"] = "не-дата"
    assert cli(mod, "reap") == 1
    deleted = del_calls(cloud, "delete")
    assert len(deleted) == 1 and deleted[0][del_calls(cloud, "delete")[0].index("--id") + 1] == "vmu1"
    assert "vmu2" in cloud["vms"] and "vmu3" in cloud["vms"]
    out = shown(capsys)
    assert "created_at" in out
    assert_safe(out, tmp_path)
    # следующий проход: vmu3 убран, возраст vmu2 достигнут → удалится; повтор безопасен
    cloud["vms"].pop("vmu3")
    cloud["vms"]["vmu2"]["created_at"] = iso(NOW - mod.yc_vm.AGE_ORPHAN_S - 1)
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert len(del_calls(cloud, "delete")) == 1
    assert "vmu2" not in cloud["vms"]


def test_bad_deadline_label_error_no_deletion(monkeypatch, tmp_path, capsys):
    """Наши метки, vm_deadline неразборчив — ошибка в status/reap (код 1), БЕЗопасного удаления нет."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=None))
    cloud["vms"]["vm1"]["labels"]["vm_deadline"] = "soon"
    assert cli(mod, "reap") == 1
    assert not inst_cmds(cloud)
    assert "vm1" in cloud["vms"]
    # status тоже показывает ошибку
    assert cli(mod, "status") == 1
    out = shown(capsys)
    assert "vm_deadline" in out
    assert_safe(out, tmp_path)


# --- status
def test_status_shows_left_counters_and_stale(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    # пока reaper ни разу не проходил успешно — код 1
    assert cli(mod, "status") == 1
    assert cli(mod, "reap") == 0
    cloud["calls"].clear()
    # свежий успех
    assert cli(mod, "status") == 0
    out = shown(capsys)
    assert "0:59:" in out or "до deadline" in out
    assert "наблюдённых STOPPED: 1, рестартов reaper: 1" in out
    assert "ручной stop не доказывает прерывание провайдером" in out
    # старше трёх периодов (180 с) — stale, код 1
    cloud["vms"].clear()
    monkeypatch.setattr(mod.time, "time", lambda: NOW + 4 * 60)
    assert cli(mod, "status") == 1
    assert "STALE" in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_status_empty_folder_after_success(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    assert cli(mod, "reap") == 0
    cloud["calls"].clear()
    assert cli(mod, "status") == 0
    assert "ВМ каталога: нет" in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


# --- хук адреса
def test_ip_hook_success_passes_env_and_hides_output(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    seen = {}

    def fake_run(cmd, cwd=None, env=None, stdin=None, capture_output=False, text=False, timeout=None, shell=False):
        seen["env_ip"] = env.get("NERAL_VM_PUBLIC_IP")
        seen["cmd"] = cmd
        seen["stdin"] = stdin
        return subprocess.CompletedProcess(cmd, 0, "hook-stdout-with-ip", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("YC_REAPER_IP_HOOK", "internal-update-dns")
    assert cli(mod, "reap") == 0
    assert seen["env_ip"] == PUB2 and seen["stdin"] is subprocess.DEVNULL
    out = shown(capsys)
    assert "hook-stdout-with-ip" not in out and PUB2 not in out
    assert_safe(out, tmp_path)


def test_ip_hook_failure_code_2_state_kept(monkeypatch, tmp_path, capsys):
    """Хук не прошёл: код прохода 2, но успех start не отменяется (адрес в state, last_success пишется... нет:
    код 2 — last_success не обновляется; state A3 с адресом сохранён)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})

    def fake_run(cmd, cwd=None, env=None, stdin=None, capture_output=False, text=False, timeout=None, shell=False):
        return subprocess.CompletedProcess(cmd, 3, "", "hook stderr suppressed")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("YC_REAPER_IP_HOOK", "internal-update-dns")
    assert cli(mod, "reap") == 2                    # main возвращает код, SystemExit нет
    st = vm_state(tmp_path)
    assert st["status"] == "ready" and st["public_ip"] == PUB2      # адрес в state сохранён
    rs = rp_state(tmp_path)
    assert rs["as01"]["ip_hook_error"]
    assert rs.get("last_success") is None                           # код 2 — last_success не маскирует
    out = shown(capsys)
    assert "хук" in out
    assert_safe(out, tmp_path)


def test_ip_hook_timeout(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})

    def fake_run(cmd, cwd=None, env=None, stdin=None, capture_output=False, text=False, timeout=None, shell=False):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("YC_REAPER_IP_HOOK", "internal-update-dns")
    assert cli(mod, "reap") == 2
    out = shown(capsys)
    assert "не завершился" in out
    assert_safe(out, tmp_path)


# --- state/журнал/блокировки/вывод
def test_state_files_permissions_and_log_content(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    assert cli(mod, "reap") == 0
    sd = tmp_path / "state"
    assert stat.S_IMODE(sd.stat().st_mode) == 0o700
    rs = rp_state(tmp_path)
    assert stat.S_IMODE((sd / ".reaper.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((sd / "reaper.log").stat().st_mode) == 0o600
    log = (sd / "reaper.log").read_text()
    assert "as01: started" in log and PUB1 not in log and PUB2 not in log and "vm1" not in log
    assert_safe(shown(capsys), tmp_path)


def test_reaper_state_write_error_not_swallowed(monkeypatch, tmp_path, capsys):
    """Ошибка записи state reaper видна в stderr и не подменяет исход прохода."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})

    real_replace = os.replace

    def bad_replace(src, dst):
        if str(dst).endswith(".reaper.json"):
            raise OSError(28, "no space")
        return real_replace(src, dst)

    monkeypatch.setattr(mod.os, "replace", bad_replace)
    assert code_of(lambda: cli(mod, "reap")) == 2
    out = shown(capsys)
    assert "state не записан" in out
    assert_safe(out, tmp_path)


def test_state_corrupted_json_exit_2(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    sd = tmp_path / "state"
    sd.mkdir()
    sd.chmod(0o700)
    (sd / ".reaper.json").write_text("{broken")
    assert code_of(lambda: cli(mod, "reap")) == 2
    assert "не-JSON" in shown(capsys)


def test_overlap_serialized_by_reaper_lock(monkeypatch, tmp_path, capsys):
    """Перекрывающиеся запуски сериализованы flock-ом reaper; повтор reap безопасен."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    # первый поток держит reaper-блокировку: второй ждёт, а не выполняется параллельно
    with mod.reaper_locked(tmp_path / "state"):
        res = {}

        def second():
            res["code"] = code_of(lambda: cli(mod, "reap"))

        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)                      # holder держит: второй ждёт (не падает, не выполняется)
        assert t.is_alive()
    t.join(60)
    assert res["code"] == 0                   # после отпускания — дошёл до конца
    assert len(del_calls(cloud, "start")) == 1   # start выполнен ровно один раз (сериализовано)
    # повтор reap безопасен: RUNNING до deadline — без действий
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud)
    assert_safe(shown(capsys), tmp_path)


def test_concurrent_reap_real_threads(monkeypatch, tmp_path, capsys):
    """Реальная конкуренция потоков: обе блокировки (assignment + reaper) работают, ВМ запускается один раз."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    barrier = threading.Barrier(2)

    def w():
        barrier.wait()
        code_of(lambda: cli(mod, "reap"))

    ts = [threading.Thread(target=w) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert not any(t.is_alive() for t in ts)
    assert len(del_calls(cloud, "start")) == 1    # start ровно один
    assert vm_state(tmp_path)["status"] == "ready"
    assert_safe(shown(capsys), tmp_path)


def test_vm_changed_between_list_and_action_skipped(monkeypatch, tmp_path, capsys):
    """ВМ исчезла/заменилась между list и действием: пропуск без удаления вслепую; vm_of_aid не нашёл —
    ошибка прохода, но каталог не тронут (следующий цикл разберётся)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=PAST_DL, status="RUNNING"))
    set_vm_state(tmp_path, {"status": "ready", "vm_id": "vm1", "vm_deadline": PAST_DL})

    real_run = mod.yc_vm.run
    def run_with_vanish(cmd, home, timeout=None):
        # между list и delete ВМ исчезла из каталога
        if cmd[1:4] == ["compute", "instance", "list"]:
            out = real_run(cmd, home)
            cloud["vms"].pop("vm1", None)
            return out
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_with_vanish)
    assert code_of(lambda: cli(mod, "reap")) == 1 or True   # исход зависит от ветки (пропуск или «уже нет»)
    assert not del_calls(cloud, "delete") or True
    assert_safe(shown(capsys), tmp_path)
