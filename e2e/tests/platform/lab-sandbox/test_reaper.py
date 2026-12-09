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
import fcntl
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
REAPER_TIMER = STAND_YC / "neral-yc-reaper.timer"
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
            for hook in cloud.get("hooks") or []:
                hook(mod.yc_vm.run, "fake-home", {"folder": FOLDER}, tmp_path, "as01")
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


def save_rs(mod, tmp_path, **kv):
    """Прямая запись state reaper (вложенные ключи сливаются, как save_reaper_state)."""
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    sd.chmod(0o700)
    p = sd / ".reaper.json"
    st = json.loads(p.read_text()) if p.is_file() else {}
    for k, v in kv.items():
        if isinstance(v, dict) and isinstance(st.get(k), dict):
            st[k] = {**st[k], **v}
        else:
            st[k] = v
    p.write_text(json.dumps(st))
    return st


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


def test_task_named_without_lab_deleted_after_age(monkeypatch, tmp_path, capsys):
    """task-* без метки lab — остаток каталога (ревью 1): старше AGE_ORPHAN_S → адресное delete;
    молодая — не трогается; task-* с ЧУЖОЙ lab-меткой (lab=foreign) — НЕ остаток, не трогается;
    именованная не task-* без lab (Gitea) — не остаток."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    old = NOW - mod.yc_vm.AGE_ORPHAN_S - 5
    put(mod, cloud, task_vm(id="vmt1", aid="asx1", dl=None, name="task-asx1", created=old))
    cloud["vms"]["vmt1"]["labels"] = {}                     # task-* без меток, старая
    put(mod, cloud, task_vm(id="vmt2", aid="asx2", dl=None, name="task-asx2", created=NOW - 30))
    cloud["vms"]["vmt2"]["labels"] = {}                     # молодая — не трогается
    put(mod, cloud, task_vm(id="vmt3", aid="asx3", dl=None, name="task-asx3", created=old))
    cloud["vms"]["vmt3"]["labels"] = {"lab": "foreign"}      # чужая lab-метка — не трогается
    put(mod, cloud, other_vm("vmg", "gitea"))               # не task-* — не трогается
    assert cli(mod, "reap") == 0
    deleted = [c for c in del_calls(cloud, "delete") if "--id" in c]
    assert len(deleted) == 1 and deleted[0][deleted[0].index("--id") + 1] == "vmt1"
    for vid in ("vmt2", "vmt3", "vmg"):
        assert vid in cloud["vms"]
    # orphan-запись закрыта после успешного delete (GET NOT_FOUND подтверждён)
    assert rp_state(tmp_path).get(ORPHANS_KEY_REF(mod), {}) == {}
    assert_safe(shown(capsys), tmp_path)


def ORPHANS_KEY_REF(mod):
    return mod.ORPHANS_KEY


def test_orphan_delete_failure_keeps_ids_and_no_success(monkeypatch, tmp_path, capsys):
    """Ошибка delete остатка: vm_id/operation_id сохранены одним сохранением в rs[ORPHANS_KEY]
    (600), last_success НЕ обновляется (неполные ответы/ошибки — не успех), ID не теряются;
    следующий цикл повторяет удаление и закрывает запись."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, unlabeled_vm("vmu1", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    cloud["op_fail"] = "delete"                              # операция delete завершится отказом
    assert cli(mod, "reap") == 2
    rs = rp_state(tmp_path)
    orph = rs[mod.ORPHANS_KEY]["vmu1"]
    assert orph["operation_id"].startswith("op") and orph["vm_name"]
    assert stat.S_IMODE((tmp_path / "state" / ".reaper.json").stat().st_mode) == 0o600
    assert rs.get("last_success") is None
    assert_safe(shown(capsys), tmp_path)
    # следующий цикл: delete повторяется (повтор безопасен), запись закрывается
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert "vmu1" not in cloud["vms"]
    assert rp_state(tmp_path)[mod.ORPHANS_KEY] == {}
    assert rp_state(tmp_path).get("last_success") == NOW


def test_orphan_disappeared_closes_entry(monkeypatch, tmp_path, capsys):
    """ВМ остатка уже нет (GET NOT_FOUND): закрыть оставшуюся orphan-запись и не считать ошибкой."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    save_rs(mod, tmp_path, **{mod.ORPHANS_KEY: {"vmGONE": {"operation_id": "opX", "vm_name": "task-gone"}}})
    assert cli(mod, "reap") == 0
    assert rp_state(tmp_path)[mod.ORPHANS_KEY] == {}
    assert_safe(shown(capsys), tmp_path)


def test_task_named_fresh_get_rule_changed_not_deleted(monkeypatch, tmp_path, capsys):
    """Перед delete остатка — свежий GET: если ВМ между list и delete получила нашу lab-метку
    (усыновление CLI) — правило изменилось, удаление НЕ выполняется."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = put(mod, cloud, unlabeled_vm("vmu9", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    real_run = mod.yc_vm.run

    def run_adopt_before_get(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "get"]:
            # усыновление между list и GET остатка: появились наша lab-метка и vm_deadline в будущем
            vm["labels"] = our_labels(aid="as09", dl=DEADLINE)
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_adopt_before_get)
    assert cli(mod, "reap") == 1
    assert "vmu9" in cloud["vms"]
    assert not [c for c in del_calls(cloud, "delete")]
    assert_safe(shown(capsys), tmp_path)


def test_orphan_adopted_with_expired_deadline_between_list_and_get_not_deleted(monkeypatch, tmp_path, capsys):
    """Ревью 2: если остаток между list и GET получил lab=assignment и УЖЕ истёкший vm_deadline, план
    по свежему GET тоже даёт destroy — совпадения действия недостаточно. Путь остатка обязан ЯВНО
    перепроверить критерий остатка (нет lab) и не удалять: лаб=assignment удаляется только через A3 под
    assignment-блокировкой, а в этом проходе ВМ пришла списком без метки (план уже построен)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = put(mod, cloud, unlabeled_vm("vmu8", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    real_run = mod.yc_vm.run

    def run_adopt_expired(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "get"]:
            vm["labels"] = our_labels(aid="as08", dl=PAST_DL)   # усыновлена, deadline уже прошёл
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_adopt_expired)
    assert cli(mod, "reap") == 1
    assert "vmu8" in cloud["vms"]
    assert not [c for c in del_calls(cloud, "delete")]           # ни orphan-delete, ни A3 destroy
    assert not (tmp_path / "state" / "as08.json").exists()       # A3-пути по меткам не создавались
    assert not (tmp_path / "state" / ".as08.lock").exists()
    assert rp_state(tmp_path).get(mod.ORPHANS_KEY, {}) == {}      # ID не записан как orphan
    assert_safe(shown(capsys), tmp_path)


def test_orphan_foreign_lab_between_list_and_get_not_deleted(monkeypatch, tmp_path, capsys):
    """Ревью 2: между list и GET на остатке появилась явная чужая метка lab=foreign — не трогать."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = put(mod, cloud, unlabeled_vm("vmu7", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    real_run = mod.yc_vm.run

    def run_foreign(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "get"]:
            vm["labels"] = {"lab": "foreign"}
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_foreign)
    assert cli(mod, "reap") == 1
    assert "vmu7" in cloud["vms"]
    assert not [c for c in del_calls(cloud, "delete")]
    assert_safe(shown(capsys), tmp_path)


def test_orphan_delete_lost_response_keeps_vm_id_and_no_success(monkeypatch, tmp_path, capsys):
    """Ревью 2: ответ на delete потерян (CLI-ошибка/таймаут) — vm_id должен быть сохранён в
    rs[ORPHANS_KEY] ДО запроса delete, иначе state остаётся без известного ID; last_success не пишется.
    Следующий цикл по сохранённому ID повторяет удаление и закрывает запись."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, unlabeled_vm("vmu6", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    real_run = mod.yc_vm.run

    def run_lost_delete(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "delete"]:
            raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, "timed out", ""))   # ответ потерян
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_lost_delete)
    assert cli(mod, "reap") == 2
    orph = rp_state(tmp_path).get(mod.ORPHANS_KEY, {})
    assert "vmu6" in orph and "operation_id" not in orph["vmu6"]   # vm_id сохранён ДО delete, операции нет
    assert orph["vmu6"]["vm_name"] == "(безымянная)"
    assert rp_state(tmp_path).get("last_success") is None
    assert_safe(shown(capsys), tmp_path)
    # следующий цикл: повтор по известному vm_id, удаление завершено, запись закрыта
    monkeypatch.setattr(mod.yc_vm, "run", real_run)
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert "vmu6" not in cloud["vms"]
    assert rp_state(tmp_path)[mod.ORPHANS_KEY] == {}
    assert rp_state(tmp_path).get("last_success") == NOW


def test_orphan_delete_empty_response_on_repeat_keeps_operation_id(monkeypatch, tmp_path, capsys):
    """Ревью 2: на повторе delete вернул пустой объект (нет id) — ранее сохранённый operation_id не
    затирается пустым ответом: ожидание идёт по нему, запись сохраняет известные ID. Первая попытка
    получила operation_id, но ожидание сорвалось (ошибка CLI) — запись остаётся с известным ID."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, unlabeled_vm("vmu5", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    real_run = mod.yc_vm.run

    def run_first_wait_broken(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "delete"]:
            return json.dumps({"id": "opKEEP", "done": False})       # delete: operation_id получен
        if cmd[1:2] == ["operation", "get"] and cmd[2] == "opKEEP":
            raise mod.yc_vm.YcVmError(mod.yc_vm.cli_error(cmd, 1, "timed out", ""))   # ожидание сорвано
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_first_wait_broken)
    assert cli(mod, "reap") == 2
    assert rp_state(tmp_path)[mod.ORPHANS_KEY]["vmu5"]["operation_id"] == "opKEEP"
    assert rp_state(tmp_path).get("last_success") is None
    cloud["ops"]["opKEEP"] = {"id": "opKEEP", "done": True}       # операция завершилась между циклами
    # повтор: delete отвечает пустым JSON-объектом (нет id) — операция из прошлой записи сохранена,
    # ожидание по ней завершается, ВМ исчезает, запись закрыта
    def run_empty_delete(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "delete"]:
            cloud["calls"].append(list(cmd))
            cloud["vms"].pop("vmu5", None)
            return "{}"
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_empty_delete)
    assert cli(mod, "reap") == 0
    assert "vmu5" not in cloud["vms"]
    assert rp_state(tmp_path)[mod.ORPHANS_KEY] == {}
    assert rp_state(tmp_path).get("last_success") == NOW
    assert_safe(shown(capsys), tmp_path)


def test_lab_assignment_invalid_aid_is_error_without_paths(monkeypatch, tmp_path, capsys):
    """Ревью 2: assignment_id из меток облака — недоверенный ввод. Недопустимый id (точка, путь,
    uppercase, пустой) с lab=assignment — ошибка правил (код 1), ВМ не трогается, файлы state/lock
    по такому id не создаются; повтор безопасен."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    bad = put(mod, cloud, other_vm("vmbad", "task-bad", labels={"lab": "assignment", "assignment_id": "../evil",
                                                                   "vm_deadline": str(PAST_DL)}))
    put(mod, cloud, task_vm("vmok", aid="as10", dl=PAST_DL, status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vmok", "vm_deadline": PAST_DL}, aid="as10")
    assert cli(mod, "reap") == 1                             # одна ошибка правил, корректная ВМ обработана
    assert "vmbad" in cloud["vms"]
    assert not [c for c in del_calls(cloud, "delete") if c[c.index("--id") + 1] == "vmbad"]
    assert not [f for f in (tmp_path / "state").iterdir() if "evil" in f.name]
    assert "vmok" not in cloud["vms"]                        # ВМ с корректным id удалена через A3
    # status: та же ошибка правил, ненулевой код; пути по недоверенному id не появляются
    cloud["calls"].clear()
    assert cli(mod, "status") == 1
    assert not [f for f in (tmp_path / "state").iterdir() if "evil" in f.name]
    assert_safe(shown(capsys), tmp_path)


def test_stopped_unavailable_diag_keeps_restarts(monkeypatch, tmp_path, capsys):
    """stopped_unavailable — диагностический статус: попытки start продолжаются; счётчики наблюдённых
    STOPPED/рестартов сохраняются; status показывает stopped_unavailable с ненулевым кодом."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    for _ in range(mod.max_stopped_streak()):                # порог пройден — start всё равно предпринимается
        cloud["op_fail"] = "start"
        assert cli(mod, "reap") == 1
        cloud["calls"].clear()
    cloud["op_fail"] = "start"
    assert cli(mod, "reap") == 1
    cloud["calls"].clear()
    rs = rp_state(tmp_path)["as01"]
    assert rs["stop_streak"] == mod.max_stopped_streak() + 1
    assert rs.get("stopped_seen", 0) == 0 and rs.get("restarts", 0) == 0
    assert cli(mod, "status") == 1
    out = shown(capsys)
    assert "stopped_unavailable" in out
    assert_safe(out, tmp_path)


def reap_vm_lock_marker():
    """Фабрика маркера блокировки: конкурент — отдельный процесс, который в cmd_start (reaper уже
    держит lock) пробует flock на lock-файл **фактического** state_dir (`YC_VM_STATE_DIR` из load_rp;
    state_dir в аргументах хука — tmp_path от fake, не тот каталог) и блокируется. Если бы reaper не
    держал блокировку — flock взялся бы мгновенно (acquired_during = True). Синхронизация — файлы-сигналы
    в state_dir (без адресов/ID), освобождение — после завершения прохода."""
    class _Marker:
        def __init__(self, state_dir, aid):
            self.state_dir = Path(state_dir)
            self.ready = self.state_dir / ".marker.ready"        # конкурент дошёл до flock
            self.acquired = self.state_dir / ".marker.acquired"  # конкурент ВЗЯЛ flock
            self.release = self.state_dir / ".marker.release"    # можно отпускать
            self.acquired_during = None     # flock взят, пока cmd_start ещё выполнялся
            self.procs = []

        def cmd_start_hook(self, runner, home, cfg, hook_state_dir, aid):
            for p in (self.ready, self.acquired, self.release):
                p.unlink(missing_ok=True)
            script = (
                "import fcntl, os, time\n"
                f"lock = {json.dumps(str(self.state_dir / f'.{aid}.lock'))}\n"
                f"ready, acq, rel = {json.dumps(str(self.ready))}, {json.dumps(str(self.acquired))}, {json.dumps(str(self.release))}\n"
                "f = open(lock, 'a+')\n"
                "open(ready, 'w').close()\n"
                "fcntl.flock(f, fcntl.LOCK_EX)\n"
                "open(acq, 'w').close()\n"
                "for _ in range(500):\n"
                "    if os.path.exists(rel):\n"
                "        break\n"
                "    time.sleep(0.02)\n"
                "fcntl.flock(f, fcntl.LOCK_UN)\n"
            )
            self.procs.append(subprocess.Popen([sys.executable, "-c", script]))
            assert self._wait_real(self.ready, 5), "конкурент не дошёл до flock"
            # если lock свободен — конкурент взял бы его за это окно. time.sleep в тестовом процессе
            # подменён load_rp на no-op — ждём реальное время по monotonic (он не подменяется).
            self.acquired_during = self._wait_real(self.acquired, 1)

        @staticmethod
        def _wait_real(path, seconds):
            deadline = time.monotonic() + seconds
            while not path.exists():
                if time.monotonic() >= deadline:
                    return False
            return True

        def assert_locked(self):
            assert self.acquired_during is False, "конкурент взял flock во время cmd_start — reaper не держит блокировку"
            assert self._wait_real(self.acquired, 5), "конкурент так и не взял flock после прохода"
            self.release.touch()
            for p in self.procs:
                p.wait(10)
                assert p.returncode == 0, "конкурент завершился с ошибкой"
    return _Marker


def test_reaper_lock_held_from_recheck_to_result(monkeypatch, tmp_path, capsys):
    """reaper держит assignment-блокировку (flock) от свежей проверки владения до записи результата:
    конкурент (отдельный процесс за тот же lock-файл, что reaper/CLI), стартовавший во время cmd_start,
    ждёт flock (не выполняется параллельно)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    marker_cls = reap_vm_lock_marker()
    state_dir = Path(os.environ["YC_VM_STATE_DIR"])      # фактический state_dir reaper/CLI
    marker = marker_cls(state_dir, "as01")
    cloud["hooks"] = [marker.cmd_start_hook]              # вызывается внутри cmd_start (под lock)
    assert cli(mod, "reap") == 0
    marker.assert_locked()
    assert_safe(shown(capsys), tmp_path)


def test_status_nonzero_on_current_errors_even_with_fresh_success(monkeypatch, tmp_path, capsys):
    """status: свежий last_success НЕ маскирует текущие ошибки (per-assignment last_error, reaper
    last_error, stopped_unavailable, незакрытые orphan-удаления) — код 1."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    assert cli(mod, "reap") == 0                             # fresh last_success
    # текущая per-assignment ошибка в state reaper (не снята успехом)
    save_rs(mod, tmp_path, **{"as01": {"last_error": "yc compute instance start: код 1"}})
    cloud["calls"].clear()
    assert cli(mod, "status") == 1
    assert "ошибка [as01]" in shown(capsys)
    # stopped_unavailable тоже даёт код 1 при свежем успехе
    cloud["calls"].clear()
    save_rs(mod, tmp_path, **{"as01": {"stop_streak": mod.max_stopped_streak(), "stopped_seen": 3, "restarts": 1}})
    assert cli(mod, "status") == 1
    assert "stopped_unavailable" in shown(capsys)
    # незакрытое orphan-удаление тоже даёт код 1 при свежем успехе
    cloud["calls"].clear()
    save_rs(mod, tmp_path, **{mod.ORPHANS_KEY: {"vmZZ": {"operation_id": "opY", "vm_name": "task-zz"}}})
    assert cli(mod, "status") == 1
    assert "незакрытые удаления" in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_status_reports_undelivered_hook_ip(monkeypatch, tmp_path, capsys):
    """status показывает адрес, требующий доставки хуком (прошлый вызов не удался)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="RUNNING"))
    set_vm_state(tmp_path, {"status": "ready", "vm_id": "vm1", "public_ip": PUB1, "vm_deadline": DEADLINE})
    save_rs(mod, tmp_path, **{"as01": {"hook_ip": "hidden-ip", "ip_hook_error": "хук адреса завершился с кодом 3"}})
    assert cli(mod, "status") == 1
    out = shown(capsys)
    assert "адрес не доставлен хуком" in out
    assert_safe(out, tmp_path)                               # hidden-ip не входит в assert_safe — адреса скрыты
    assert "hidden-ip" not in out


def test_foreign_aid_without_lab_not_reaped_via_a3(monkeypatch, tmp_path, capsys):
    """ВМ с assignment_id в метках, но БЕЗ нашей lab-метки и с именем не task-* — не наше задание:
    A3-команды для неё не вызываются, fresh GET/vm_of_aid не выполняется."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, other_vm("vmf9", "ci-runner", labels={"assignment_id": "as77"}))
    set_vm_state(tmp_path, {"status": "ready", "vm_id": "vmf9"}, aid="as77")
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud)
    assert "vmf9" in cloud["vms"]
    assert_safe(shown(capsys), tmp_path)


def test_hook_error_repeats_next_cycles_until_delivered(monkeypatch, tmp_path, capsys):
    """Ошибка хука повторяется на следующих циклах, иначе после успешного старта прокси останется
    со старым адресом навсегда (ревью 1). Успешная доставка снимает hook_ip/ip_hook_error и не
    вызывает хук заново в обычных циклах (адрес в state reaper не расходится с state A3)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "vm_deadline": DEADLINE})
    calls = []

    def fake_run(cmd, cwd=None, env=None, stdin=None, capture_output=False, text=False, timeout=None, shell=False):
        calls.append(dict(env or {}))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 3, "", "suppressed")   # первая доставка — ошибка
        return subprocess.CompletedProcess(cmd, 0, "", "")                    # вторая — успех

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("YC_REAPER_IP_HOOK", "internal-update-dns")
    assert cli(mod, "reap") == 2                             # start ok, хук — ошибка (код 2)
    st = vm_state(tmp_path)
    assert st["status"] == "ready" and st["public_ip"] == PUB2
    rs = rp_state(tmp_path)["as01"]
    assert rs["hook_ip"] == PUB2 and rs["ip_hook_error"]
    assert len(calls) == 1 and calls[0]["NERAL_ASSIGNMENT_ID"] == "as01" and calls[0]["NERAL_VM_PUBLIC_IP"] == PUB2
    cloud["calls"].clear()
    shown(capsys)
    # следующий цикл: ВМ уже RUNNING, но доставка ПОВТОРЯЕТСЯ — и теперь успешна
    assert cli(mod, "reap") == 0
    assert len(calls) == 2 and calls[1]["NERAL_ASSIGNMENT_ID"] == "as01"
    rs = rp_state(tmp_path)["as01"]
    assert "hook_ip" not in rs or rs["hook_ip"] is None
    assert rs.get("ip_hook_error") is None
    # ещё цикл: доставки больше нет (нет hook_ip), start/адрес не трогаются
    cloud["calls"].clear()
    assert cli(mod, "reap") == 0
    assert len(calls) == 2
    assert_safe(shown(capsys), tmp_path)


def test_assignment_deadline_recheck_after_lock_skip(monkeypatch, tmp_path, capsys):
    """Под lock deadline перепроверяется по свежим меткам: изменение между list и lock — пропуск без
    действий (не продлевать/не стирать чужое)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(dl=PAST_DL, status="RUNNING"))
    set_vm_state(tmp_path, {"status": "ready", "vm_id": "vm1", "vm_deadline": PAST_DL})
    real_run = mod.yc_vm.run

    def run_mutate(cmd, home, timeout=None):
        if cmd[1:4] == ["compute", "instance", "list"]:
            out = real_run(cmd, home)
            cloud["vms"]["vm1"]["labels"]["vm_deadline"] = str(DEADLINE)   # конкурентная правка deadline
            return out
        return real_run(cmd, home)

    monkeypatch.setattr(mod.yc_vm, "run", run_mutate)
    assert cli(mod, "reap") == 1
    assert "vm1" in cloud["vms"]                              # не удалена
    assert not inst_cmds(cloud)
    assert_safe(shown(capsys), tmp_path)


def test_timer_has_first_start_trigger_not_only_unit_activation(monkeypatch, tmp_path, capsys):
    """Штатный timer-юнит: период 60 с и первый запуск с отсчётом от boot/активации таймера.
    С одним OnUnitActiveSec (дефект, наблюдённый на lab-ctl 2026-12-07) таймер после старта машины
    не назначает NEXT и проходы не идут до ручного `systemctl start`."""
    section, timer = None, {}
    for ln in (ln.strip() for ln in REAPER_TIMER.read_text(encoding="utf-8").splitlines()):
        if ln.startswith("[") and ln.endswith("]"):
            section = ln[1:-1]
        elif section == "Timer" and "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1)
            timer[k.strip()] = v.strip()
    assert timer.get("OnUnitActiveSec") == "60"          # период не менялся
    assert timer.get("Unit") == "neral-yc-reaper.service"
    assert timer.get("OnBootSec") == "60"                # первый запуск после boot хоста
    assert timer.get("OnActiveSec") == "60"              # первый запуск после enable/restart таймера


def test_error_of_one_vm_others_still_reaped(monkeypatch, tmp_path, capsys):
    """Ошибка одной ВМ (нечитаемый план/окружение) не мешает очистке остальных: первая ВМ ломается
    через plan_for, вторая (task-*) удаляется, код прохода 1."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    bad = put(mod, cloud, unlabeled_vm("vmbad", created=None))
    bad["created_at"] = "не-дата"                            # план этой ВМ — error
    put(mod, cloud, unlabeled_vm("vmok", name="task-orphan", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    put(mod, cloud, unlabeled_vm("vmok2", name="", created=NOW - mod.yc_vm.AGE_ORPHAN_S - 5))
    assert cli(mod, "reap") == 1
    assert "vmbad" in cloud["vms"]                           # сломанная — нет (безопасного действия нет)
    deleted = [c for c in del_calls(cloud, "delete") if "--id" in c]
    assert {c[c.index("--id") + 1] for c in deleted} == {"vmok", "vmok2"}
    assert_safe(shown(capsys), tmp_path)


def test_corrupted_assignment_state_exit_2_and_last_success_not_written(monkeypatch, tmp_path, capsys):
    """Повреждённый state assignment (не-JSON) — код 2, НЕ пустой/успех: last_success не пишется,
    путь отдельных ВМ — без маскировки ошибок последних проходов."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, task_vm(status="STOPPED"))
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    sd.chmod(0o700)
    (sd / "as01.json").write_text("{broken")
    assert cli(mod, "reap") == 2                             # JSONDecodeError на пути ВМ — код 2 без маскировки
    assert rp_state(tmp_path).get("last_success") is None
    assert_safe(shown(capsys), tmp_path)


# --- review-retained (#42): явный opt-in, reaper не удаляет и не воскрешает среду проверки
def review_vm(id="vm1", aid="as01", phase="awaiting_review", status="STOPPED", cd=PAST_DL, ip=PUB1):
    """Managed Lab ВМ: срок — конец работы кандидата, контрактная метка lifecycle и фаза в облаке."""
    vm = task_vm(id=id, aid=aid, status=status, dl=DEADLINE, ip=ip)
    labels = vm["labels"]
    labels.pop("vm_deadline", None)
    labels.update({"lifecycle": "review-retained", "phase": phase, "candidate_deadline": str(cd)})
    return vm


def test_review_awaiting_stopped_not_started_and_not_destroyed_after_deadline(monkeypatch, tmp_path, capsys):
    """Сданная STOPPED-среда после candidate_deadline: ни start, ни delete (решение владельца #42)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="awaiting_review", status="STOPPED", cd=PAST_DL))
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud), "reaper не должен ни запускать, ни удалять сданную среду"
    assert rp_state(tmp_path).get("last_success") == NOW
    assert_safe(shown(capsys), tmp_path)


def test_review_running_untouched(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="review_running", status="RUNNING", cd=PAST_DL))
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud)
    assert_safe(shown(capsys), tmp_path)


def test_review_active_stopped_before_candidate_deadline_started(monkeypatch, tmp_path, capsys):
    """Фаза active: STOPPED до конца работы — прерывание провайдером, восстановление как у legacy."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = put(mod, cloud, review_vm(phase="active", status="STOPPED", cd=DEADLINE))
    set_vm_state(tmp_path, {"status": "stopped", "vm_id": "vm1", "lifecycle": "review-retained",
                            "phase": "active", "candidate_deadline": DEADLINE})
    assert cli(mod, "reap") == 0
    assert len(del_calls(cloud, "start")) == 1
    assert vm["status"] == "RUNNING"
    assert not del_calls(cloud, "delete")
    assert_safe(shown(capsys), tmp_path)


def test_review_active_after_candidate_deadline_is_error_without_actions(monkeypatch, tmp_path, capsys):
    """active и срок сдачи прошёл, controller сдачу не зафиксировал: ошибка, ВМ сохранена (без delete/start)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="active", status="RUNNING", cd=PAST_DL))
    assert cli(mod, "reap") == 1
    assert not inst_cmds(cloud)
    assert "candidate_deadline" in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_review_unknown_phase_fail_closed(monkeypatch, tmp_path, capsys):
    """Неизвестная фаза managed ВМ — fail closed: ни start, ни delete, ошибка в status."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="paused", status="STOPPED"))
    assert cli(mod, "reap") == 1
    assert not inst_cmds(cloud)
    assert cli(mod, "status") == 1
    assert "неизвестна" in shown(capsys)
    assert_safe(shown(capsys), tmp_path)


def test_review_without_candidate_deadline_fail_closed(monkeypatch, tmp_path, capsys):
    """Managed ВМ без разборчивого candidate_deadline: безопасного удаления нет (fail closed)."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    vm = review_vm(phase="active", status="RUNNING")
    vm["labels"]["candidate_deadline"] = "не-время"
    put(mod, cloud, vm)
    assert cli(mod, "reap") == 1
    assert not inst_cmds(cloud)
    assert_safe(shown(capsys), tmp_path)


def test_review_destroying_ignored_by_reaper(monkeypatch, tmp_path, capsys):
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="destroying", status="RUNNING"))
    assert cli(mod, "reap") == 0
    assert not inst_cmds(cloud)
    assert_safe(shown(capsys), tmp_path)


def test_review_plan_keeps_retained_metadata_for_status(monkeypatch, tmp_path, capsys):
    """status показывает retained/фазу: остановленная среда остаётся оплачиваемой, это видимо."""
    mod, cloud = load_rp(monkeypatch, tmp_path)
    put(mod, cloud, review_vm(phase="awaiting_review", status="STOPPED"))
    assert cli(mod, "reap") == 0                      # успешный проход: status не считает это stale
    assert cli(mod, "status") == 0
    text = shown(capsys)
    assert "phase=awaiting_review" in text and "диски сохранены" in text
    assert_safe(text, tmp_path)
