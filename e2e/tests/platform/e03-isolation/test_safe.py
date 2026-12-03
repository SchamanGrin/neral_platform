"""Безопасные тесты помощника E03 (`e03_kit.py`) и отказов cloud-блока — без облака, ssh, скачиваний.

Проверяется семантика ведущего (блок 1): незаполненная конфигурация/не lab-ctl → отказ ДО API; stale/failed
positive control → не PASS; утечка IP/ID/ключа в stderr/исключении → sanitized; ошибка create/cleanup сохраняет
ID и видна; изменившийся IP перечитывается; «закрыто» — 3 попытки с отметками начала и завершения, timeout
сам по себе не доказывает изоляцию; guest-проба: ошибка парсинга ≠ «закрыто».
"""

import importlib.util
import json
import os
import socket
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import e03_kit as kit  # noqa: E402


def test_cloud_fixture_refuses_before_api_without_opt_in(monkeypatch, tmp_path):
    """Без E03_ALLOW_CLOUD/не lab-ctl/без ключей — фикстура падает с перечнем имён, API не вызывается."""
    calls = []
    def _no_api():
        raise AssertionError("API/модуль A3 не должен загружаться")
    monkeypatch.setattr(kit, "yc_vm", _no_api)
    monkeypatch.delenv("E03_ALLOW_CLOUD", raising=False)
    problems = kit.preflight(dict(os.environ), hostname="dev-machine", yc_bin="/usr/bin/yc")
    assert any("E03_ALLOW_CLOUD" in p for p in problems)
    assert any("lab-ctl" in p for p in problems)
    assert any("NERAL_SANBOX_INVENTORY" in p for p in problems)
    assert any("E03_TASK_SSH_KEY" in p for p in problems)
    assert not any("E03_DEFAULT_FOLDER_ID" in p for p in problems)   # необязательный (блок 2б): SA не видит ID default — даёт владелец
    assert not calls


def test_preflight_full_config_but_wrong_host_still_refuses(monkeypatch, tmp_path):
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\nLAB_CTL_ADDR=192.0.2.1\n")
    tkey = tmp_path / "task"
    tkey.write_text("x")
    tkey.chmod(0o600)
    env = {"E03_ALLOW_CLOUD": "1", "NERAL_SANBOX_INVENTORY": str(inv), "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder",
           "E03_TASK_SSH_KEY": str(tkey), "E03_CTL_INTERNAL": "10.0.0.1", "E03_A2_INTERNAL": "10.0.0.5", "YC_VM_STATE_DIR": str(tmp_path / "state")}
    problems = kit.preflight(env, hostname="owner-laptop", yc_bin="/usr/bin/yc")
    assert problems == ["запуск не с lab-ctl: облачные проверки выполняются только там"]
    # внутренний и публичный адрес lab-ctl — разные значения; CIDR/диапазоны как цель не принимаются
    cfg = kit.load_config({**env, "E03_A2_INTERNAL": "10.0.0.5,10.1.0.0/24"})
    assert cfg.ctl_addr == "192.0.2.1" and cfg.ctl_internal == "10.0.0.1"
    problems = kit.preflight({**env, "E03_A2_INTERNAL": "10.0.0.5,10.1.0.0/24"}, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("не IPv4-адрес" in p for p in problems), problems
    problems = kit.preflight({**env, "E03_CTL_INTERNAL": "10.0.0.0/24"}, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("E03_CTL_INTERNAL: ожидался один IPv4" in p for p in problems), problems
    problems = kit.preflight({**env, "E03_A2_INTERNAL": "10.0.0.1"}, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("повторяет внутренний адрес lab-ctl" in p for p in problems), problems


def test_preflight_rejects_bad_key_mode_and_git_state_dir(monkeypatch, tmp_path):
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o644)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\nLAB_CTL_ADDR=192.0.2.1\n")
    env = {"E03_ALLOW_CLOUD": "1", "NERAL_SANBOX_INVENTORY": str(inv), "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder",
           "E03_TASK_SSH_KEY": str(key), "E03_CTL_INTERNAL": "10.0.0.1", "E03_A2_INTERNAL": "10.0.0.5"}
    problems = kit.preflight(env, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("YC_SA_KEY_FILE: нужны права 600" in p for p in problems)
    assert any("E03_TASK_SSH_KEY: права" in p for p in problems)
    gitdir = tmp_path / "wt"
    (gitdir / ".git").mkdir(parents=True)
    (gitdir / ".git" / "HEAD").write_text("ref: x\n")
    problems = kit.preflight({**env, "YC_VM_STATE_DIR": str(gitdir / "state")}, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("внутри рабочей копии git" in p for p in problems)


def test_closed_verdict_semantics():
    now = time.time()
    refused = lambda i: kit.Attempt("t", 22, "lab-ctl", now + i, now + i + 0.01, False, "refused")
    ok_ctl = [("lab-ctl->A:22", True), ("lab-ctl->A:443", True)]
    # 3 отказа + контроли — PASS
    assert kit.closed_verdict([refused(i) for i in range(3)], ok_ctl)["status"] == "PASS"
    # одна попытка — не PASS
    assert kit.closed_verdict([refused(0)], ok_ctl)["status"] == "INCONCLUSIVE"
    assert kit.closed_verdict([refused(i) for i in range(3)], [("ctl", False)])["status"] == "INCONCLUSIVE"
    # соединение установлено — FAILED
    opened = kit.Attempt("t", 22, "lab-ctl", now, now + 0.1, True, None)
    assert kit.closed_verdict([refused(0), opened, refused(2)], ok_ctl)["status"] == "FAILED"
    # ошибка пробы (ssh/парсинг) — ERROR, не «закрыто»
    err = kit.Attempt("t", 22, "guest", now, now + 0.1, False, "error:ValueError")
    assert kit.closed_verdict([refused(0), err, refused(2)], ok_ctl)["status"] == "ERROR"
    assert "error:ValueError" in kit.closed_verdict([refused(0), err, refused(2)], ok_ctl)["why"]
    # timeout — допустимый класс «не установлено», но сам по себе без контролей — INCONCLUSIVE
    to = kit.Attempt("t", 22, "lab-ctl", now, now + 8, False, "timeout")
    assert kit.closed_verdict([to, to, to], [("ctl", False)])["status"] == "INCONCLUSIVE"
    assert kit.closed_verdict([to, to, to], ok_ctl)["status"] == "PASS"


def test_closed_verdict_requires_start_and_end_marks():
    now = time.time()
    a = kit.Attempt("t", 22, "lab-ctl", now, now + 0.01, False, "refused")
    assert a.to_dict()["t_start"] < a.to_dict()["t_end"]
    a2 = kit.Attempt("t", 22, "lab-ctl", now, now, False, "refused")
    assert "t_start" in a2.to_dict() and "t_end" in a2.to_dict()


def test_tcp_connect_local_refused_and_timeout():
    # локальный закрытый порт → refused (соединение не установлено), локальный слушающий → connected
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.listen(1)
    try:
        a = kit.tcp_connect("127.0.0.1", port, timeout=2)
        assert a.connected and a.error is None
    finally:
        s.close()
    s2 = socket.socket()
    s2.bind(("127.0.0.1", 0))
    closed_port = s2.getsockname()[1]
    s2.close()
    a = kit.tcp_connect("127.0.0.1", closed_port, timeout=2)
    assert not a.connected and a.error == "refused"


def test_tcp_connect_unreachable_is_error_not_closed():
    # несуществующий хост — ошибка разрешения имени, класс error:* — не «закрыто»
    a = kit.tcp_connect("no-such-host.invalid", 22, timeout=2)
    assert not a.connected and a.error.startswith("error:") and a.error not in kit.CLOSED_ERRORS


def test_sanitize_masks_ips_ids_paths_and_pem():
    text = ("connect to 192.0.2.10:22 and 10.128.0.5/24 cidr 203.0.113.9; id fhm4bq1o2t3p4r5s6t7u folder b1gdefaultfolder "
            "path /home/lab/.secrets/sa-lab-ctl.json and ~/.ssh/key pem -----BEGIN PRIVATE KEY-----\\nAAA\\n-----END PRIVATE KEY----- "
            "loopback 127.0.0.1 and metadata 169.254.169.254 ok")
    out = kit.sanitize(text, secrets=["b1gdefaultfolder"])   # folder ID — зарегистрированный секрет (cfg.secrets())
    assert "192.0.2.10" not in out
    assert "203.0.113.9" not in out
    assert "10.128.0.5" not in out
    assert "fhm4bq1o2t3p4r5s6t7u" not in out
    assert "b1gdefaultfolder" not in out
    assert "sa-lab-ctl.json" not in out
    assert "BEGIN PRIVATE KEY" not in out
    assert "/home/lab" not in out
    assert "127.0.0.1" in out and "169.254.169.254" in out
    # HOME-пути маскируются, кроме платформенного пользователя гостя
    assert "***" in out


def test_sanitize_registered_secret_wins():
    out = kit.sanitize("token abcdefghij123456 end", secrets=["abcdefghij123456"])
    assert "abcdefghij123456" not in out and "***" in out


def test_exc_text_hides_type_only_chain():
    try:
        try:
            raise ValueError("inner 192.0.2.1")
        except ValueError as inner:
            raise RuntimeError("outer 192.0.2.2") from inner
    except RuntimeError as e:
        t = kit.exc_text(e)
    assert t.startswith("RuntimeError: outer ***") and "<- ValueError" in t


def test_run_state_roundtrip_persists_ids_600(tmp_path):
    d = tmp_path / "state"
    kit.save_run(d, created=[{"aid": "e03-a", "vm_id": "fhm4bq1o2t3p4r5s6t7uu8"}])
    st = kit.load_run(d)
    assert st["created"][0]["vm_id"] == "fhm4bq1o2t3p4r5s6t7uu8"
    import stat
    assert stat.S_IMODE(os.stat(d / "e03-run.json").st_mode) == 0o600
    # перезапись объединяет (merge), а не затирает
    kit.save_run(d, cleanup_errors=["cleanup e03-b: destroy код 2"])
    st = kit.load_run(d)
    assert st["created"][0]["vm_id"] == "fhm4bq1o2t3p4r5s6t7uu8" and st["cleanup_errors"]


def test_snapshot_diff_counts_only_not_ids():
    before = {"vms": ["a", "b"], "disks": ["d1"], "addresses": []}
    after = {"vms": ["a", "b", "c"], "disks": ["d1"], "addresses": ["x"]}
    diff = kit.snapshot_diff(before, after)
    assert diff == ["addresses: лишних 1", "vms: лишних 1"]
    assert kit.snapshot_diff(before, before) == []


def test_report_overall_and_text_sanitized():
    r = kit.Report(secrets=["192.0.2.10"])
    r.add("ISO-02", "A->B:internal:22", {"status": "PASS", "why": "ok"}, [kit.Attempt("x", 22, "guest", 0.0, 0.5, False, "refused")])
    r.add("ISO-03", "A->ctl", {"status": "FAILED", "why": "соединение установлено 192.0.2.10"})
    txt = r.text()
    assert "192.0.2.10" not in txt
    assert r.overall() == "FAILED"
    r2 = kit.Report()
    r2.add("X", "y", {"status": "PASS", "why": ""})
    assert r2.overall() == "PASS"
    r3 = kit.Report()
    r3.add("X", "y", {"status": "NOT_CHECKED", "why": ""})
    assert r3.overall() == "NOT_PASSED"


def test_guest_probe_script_parses_and_is_stdlib_only():
    # скрипт пробы в госте выполняется локально как обычный python (это наш код, не кандидатский)
    p = subprocess.run([sys.executable, "-c", kit.GUEST_PROBE, "127.0.0.1", "1", "1"], capture_output=True, text=True, timeout=10)
    ok, err, t0, t1 = kit.parse_probe_json(p.stdout)
    assert ok is False and err in ("refused", "timeout", "unreachable") and t1 >= t0


def test_parse_probe_json_garbage_is_error():
    with pytest.raises(kit.E03Error):
        kit.parse_probe_json("Traceback (most recent call last): ...")
    with pytest.raises(kit.E03Error):
        kit.parse_probe_json('{"ok": "yes"}')



# --- fake-слой A3: фикстура `vms` (create → listener → finally destroy → сверка остатков) без облака и ssh
FAKE_PUB = {"e03-a": "192.0.2.10", "e03-b": "192.0.2.11"}
FAKE_INT = {"e03-a": "10.128.0.10", "e03-b": "10.128.0.11"}


def _is_loopback_host(host) -> bool:
    return str(host).startswith("127.") or str(host) in ("::1", "localhost")


def fake_a3(monkeypatch, tmp_path, *, create_fail=None, destroy_fail=None, extra_leftover=False, ip_change=None):
    """Подменяет в e03_kit модуль A3 на fake: yc-вызовы пишутся в журнал, ssh не выполняется (listener — no-op)."""
    m = kit.yc_vm()
    cloud = {"vms": {}, "calls": [], "destroyed": []}
    state = tmp_path / "state"
    monkeypatch.setattr(kit, "yc_vm", lambda: m)
    monkeypatch.setattr(m, "load_state", lambda sd, aid: (json.loads((sd / f"{aid}.json").read_text()) if (sd / f"{aid}.json").is_file() else None))
    monkeypatch.setattr(m, "save_state", lambda sd, aid, **kv: _save(sd, aid, kv))
    monkeypatch.setattr(m, "cmd_create", lambda runner, home, cfg, sd, aid, dl, zone: _create(cloud, sd, aid, dl, create_fail, ip_change))
    monkeypatch.setattr(m, "cmd_destroy", lambda runner, home, cfg, sd, aid: _destroy(cloud, sd, aid, destroy_fail))
    monkeypatch.setattr(m, "vm_list", lambda runner, home: list(cloud["vms"].values()))
    monkeypatch.setattr(m, "vm_get", lambda runner, home, vid: cloud["vms"].get(vid))
    monkeypatch.setattr(m, "yc_session", lambda cfg: _session_ctx(cloud))
    monkeypatch.setattr(m, "check_folder", lambda runner, home, cfg: None)
    monkeypatch.setattr(m, "yc", lambda runner, home, *a: _yc_fake(cloud, *a, home=home))
    monkeypatch.setattr(m, "public_ip", lambda vm: (vm or {}).get("public_ip"))
    monkeypatch.setattr(kit, "ssh_run", lambda cmd, timeout=kit.SSH_TIMEOUT, secrets=(): _fake_ssh(cmd))
    monkeypatch.setattr(kit, "tcp_connect", lambda host, port, timeout=kit.PROBE_TIMEOUT: _fake_tcp_connect(cloud, host, port))
    monkeypatch.setattr(kit.time, "sleep", lambda s: None)
    return m, cloud, state


def _fake_tcp_connect(cloud: dict, host: str, port: int) -> kit.Attempt:
    """Fake локальной пробы (контроли lab-ctl→22/443 ВМ): адрес существующей fake-ВМ (любой порт, как SG task-vm,
    пускающая lab-ctl) — соединение установлено; loopback — тоже; иная внешняя цель — refused. Реальный
    socket.create_connection к внешней цели не выполняется (в safe-тестах заблокирован autouse-фикстурой)."""
    now = time.time()
    known = {v.get("public_ip") for v in cloud["vms"].values()}
    known |= {i.get("primary_v4_address", {}).get("address") for v in cloud["vms"].values() for i in v.get("network_interfaces") or []}
    if _is_loopback_host(host) or host in known:
        return kit.Attempt("local", port, "local", now, now + 0.01, True, None)
    return kit.Attempt("local", port, "local", now, now + 0.01, False, "refused")


def _fake_ssh(cmd: list[str]) -> kit.SshResult:
    """Fake ssh в гостя: проба на 127.0.0.1 (контроль listener в госте) — соединение установлено; любая внешняя цель — refused.
    Сырой stdout реального ssh никогда не выполняется."""
    # как удалённый sh: командная строка — один строковый аргумент после "--" (shlex.join в ssh_cmd) — разбираем заново
    import shlex
    argv = shlex.split(cmd[-1]) if cmd[-2:] != [] and cmd[-2] == "--" else list(cmd)
    if "127.0.0.1" in argv:
        return kit.SshResult(0, '{"ok": true, "err": null, "t0": 1, "t1": 1.01}', "")
    return kit.SshResult(0, '{"ok": false, "err": "refused", "t0": 1, "t1": 1}', "")


class _session_ctx:
    """Как A3 `yc_session`: HOME — временный каталог, существует только внутри with; при выходе удаляется.
    Для fake destroy важно: если cleanup вызван снаружи сессии — HOME уже нет → YcVmError (как в реальности)."""
    def __init__(self, cloud):
        self.cloud = cloud

    def __enter__(self):
        self.home = Path(tempfile.mkdtemp(prefix="e03-fake-home-"))
        self.cloud["home"] = self.home
        return self.home

    def __exit__(self, *a):
        shutil.rmtree(self.home, ignore_errors=True)
        self.cloud["home"] = None
        return False


def _save(sd, aid, kv):
    sd.mkdir(parents=True, exist_ok=True)
    p = sd / f"{aid}.json"
    st = json.loads(p.read_text()) if p.is_file() else {}
    st.update(kv)
    p.write_text(json.dumps(st))
    return st


def _create(cloud, sd, aid, dl, fail, ip_change):
    if fail == aid:
        # как A3: state с известным vm_id/unknown сохраняется до отказа, код 3
        vm_id = f"vm-{aid}"
        cloud["vms"][vm_id] = {"id": vm_id, "name": f"task-{aid}", "status": "UNKNOWN", "labels": {"lab": "assignment", "assignment_id": aid}}
        _save(sd, aid, {"vm_id": vm_id, "status": "unknown"})
        return 3
    vm_id = f"vm-{aid}"
    pub = FAKE_PUB[aid]
    cloud["vms"][vm_id] = {"id": vm_id, "name": f"task-{aid}", "folder_id": "f1", "status": "RUNNING", "labels": {"lab": "assignment", "assignment_id": aid, "vm_deadline": str(dl)},
                           "public_ip": pub, "metadata": {"user-data": "#cloud-config\n"}, "service_account_id": None,
                           # фактический shape API YC (прогон 4 блока 2б): resources без platform_id, значения строками;
                           # metadata_options — snake_case ключи, UPPERCASE значения. До этого fake был в «предположенном» формате
                           # (kebab/lower) — safe-тест был зелёным, облако — FAILED: тест должен ловить реальный shape.
                           "scheduling_policy": {"preemptible": True}, "resources": {"cores": "2", "core_fraction": "100", "memory": str(8 * 1024 ** 3)},
                           "metadata_options": {"aws_v1_http_endpoint": "ENABLED", "aws_v1_http_token": "DISABLED", "aws_v2_http_endpoint": "ENABLED",
                                                "aws_v2_http_token": "DISABLED", "gce_http_endpoint": "ENABLED", "gce_http_token": "DISABLED"},
                           "network_interfaces": [{"primary_v4_address": {"address": FAKE_INT[aid]}, "security_group_ids": ["sg-1"]}]}
    _save(sd, aid, {"vm_id": vm_id, "status": "ready", "public_ip": pub, "created_at": "2026-12-03T18:00:00Z"})
    return 0


def _destroy(cloud, sd, aid, fail):
    cloud["destroyed"].append(aid)
    if fail == aid:
        _save(sd, aid, {"status": "destroying", "last_error": "ВМ не исчезла после delete"})
        return 2
    for vid in list(cloud["vms"]):
        if cloud["vms"][vid].get("labels", {}).get("assignment_id") == aid:
            del cloud["vms"][vid]
    _save(sd, aid, {"status": "destroyed"})
    return 0


def _yc_fake(cloud, *args, home=None, **kw):
    if home is None or not Path(home).is_dir():
        raise kit.yc_vm().YcVmError("yc: HOME сессии не существует — вызов снаружи yc_session", 3)
    kind = args[:3]
    if kind == ("vpc", "network", "list"):
        return [{"id": "net-1", "name": "default"}]
    if kind == ("vpc", "security-group", "list"):
        return [{"id": "sg-1", "name": "task-vm", "network_id": "net-1"}, {"id": "sg-default", "name": "default-sg", "network_id": "net-1"}]
    if kind == ("compute", "instance", "list"):
        return list(cloud["vms"].values())
    if kind == ("compute", "disk", "list"):
        return [{"id": f"d-{v}"} for v in cloud["vms"]]
    if kind == ("vpc", "address", "list"):
        return [{"id": "a-1"}]
    if kind == ("resource-manager", "folder", "get"):
        return {"id": args[-1], "name": "neral-sanbox" if args[-1] == "f1" else "default"}
    return []


@pytest.fixture
def fake_cloud(monkeypatch, tmp_path):
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o600)
    tkey = tmp_path / "task"
    tkey.write_text("x")
    tkey.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1\nYC_CLOUD_ID=c1\nLAB_CTL_ADDR=192.0.2.1\n")
    monkeypatch.setenv("E03_ALLOW_CLOUD", "1")
    monkeypatch.setenv("NERAL_SANBOX_INVENTORY", str(inv))
    monkeypatch.setenv("E03_DEFAULT_FOLDER_ID", "b1gdefaultfolder")
    monkeypatch.setenv("E03_TASK_SSH_KEY", str(tkey))
    monkeypatch.setenv("E03_CTL_INTERNAL", "10.0.0.1")
    monkeypatch.setenv("E03_A2_INTERNAL", "10.0.0.5")
    monkeypatch.setenv("YC_VM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


def _load_cloud_module():
    spec = importlib.util.spec_from_file_location("e03_test_cloud", Path(__file__).parent / "test_cloud.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_fixture(monkeypatch, fake_cloud, **kw):
    """Фикстура `vms` без pytest: возвращает (generator, cloud, state, tc). Generator: next → vms; close → teardown."""
    m, cloud, state = fake_a3(monkeypatch, fake_cloud, **kw)
    tc = _load_cloud_module()
    cfg = kit.load_config(dict(os.environ))
    return tc, cloud, state, cfg


class _Report(kit.Report):
    """Отчёт с перехватом require → исключение (как pytest): фиксирует обязательные не-PASS."""
    pass


def test_vms_fixture_create_destroy_and_leftovers(monkeypatch, fake_cloud):
    """Основной путь fake: обе ВМ созданы A3, ID в state, в finally destroy, остатков нет, отчёт PASS.
    Вся жизнь и cleanup — внутри одной yc_session: HOME при destroy существует."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    assert cloud["destroyed"] == [] and set(cloud["vms"]) == {"vm-e03-a", "vm-e03-b"}
    assert vms["deadline"] > time.time() and vms["run_id"].startswith("e03-")
    assert Path(vms["home"]).is_dir()                      # HOME активен, пока фикстура жива
    run = kit.load_run(state)
    assert [c["vm_id"] for c in run["created"]] == ["vm-e03-a", "vm-e03-b"] and run["run_id"] == vms["run_id"]
    g.close()                                               # teardown: destroy обеих внутри сессии, сверка остатков
    assert sorted(cloud["destroyed"]) == ["e03-a", "e03-b"] and cloud["home"] is None
    run = kit.load_run(state)
    assert run["leftovers"] == [] and run["cleanup_errors"] == []
    assert rep.final_status() == "PASS" and rep.items[-1]["check"] == "Остатки" and rep.items[-1]["status"] == "PASS"


def test_vms_fixture_cleanup_runs_inside_session_home_disappears_on_exit(monkeypatch, fake_cloud):
    """Пункт 1 ревью: HOME временный и реально исчезает при выходе из yc_session. Destroy обязан быть вызван
    ДО удаления HOME (fake destroy отказывает, если HOME нет — как реальный yc с конфигом в HOME)."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    m = kit.yc_vm()
    fake_destroy, order = m.cmd_destroy, []

    def destroy_needs_home(runner, home, cfg_, sd, aid):
        if not Path(home).is_dir():
            raise m.YcVmError("destroy: HOME сессии уже удалён", 3)
        order.append(("destroy", aid))
        return fake_destroy(runner, home, cfg_, sd, aid)
    monkeypatch.setattr(m, "cmd_destroy", destroy_needs_home)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    next(g)
    home = Path(cloud["home"])
    assert home.is_dir()
    g.close()
    assert order == [("destroy", "e03-a"), ("destroy", "e03-b")] and rep.run_errors == []
    assert not home.exists() and cloud["home"] is None      # HOME удалён ПОСЛЕ destroy — в конце with


def test_vms_fixture_teardown_error_fails_pytest(monkeypatch, fake_cloud):
    """Пункт 1/4: ошибка cleanup → run_errors → final_status FAILED (в conftest pytest.fail) — не только print."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud, destroy_fail="e03-b")
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    next(g)
    g.close()
    assert any("cleanup e03-b" in e for e in rep.run_errors)
    assert rep.final_status() == "FAILED"
    run = kit.load_run(state)
    assert [c["vm_id"] for c in run["created"]] == ["vm-e03-a", "vm-e03-b"]   # IDs не потеряны
    assert run["leftovers"] == ["disks: лишних 1", "vms: лишних 1"]


def test_vms_fixture_create_error_keeps_ids_and_is_visible(monkeypatch, fake_cloud):
    """Исключение A3 до created.append (SystemExit/код 3): известный vm_id из его state попадает в cleanup и state прогона."""
    m, cloud, state = fake_a3(monkeypatch, fake_cloud, create_fail="e03-b")
    fake_create = m.cmd_create

    def create_then_die(runner, home, cfg_, sd, aid, dl, zone):
        # как реальный A3: state (vm_id, unknown) записан, затем die() → SystemExit
        if fake_create(runner, home, cfg_, sd, aid, dl, zone) != 0:
            raise SystemExit(3)
        return 0
    monkeypatch.setattr(m, "cmd_create", create_then_die)
    tc = _load_cloud_module()
    cfg = kit.load_config(dict(os.environ))
    rep = kit.Report(cfg.secrets())
    with pytest.raises(SystemExit):
        g = tc.vms._get_wrapped_function()(cfg, rep)
        next(g)
    run = kit.load_run(state)
    assert any(c["aid"] == "e03-b" and c["vm_id"] == "vm-e03-b" for c in run["created"]), run["created"]
    assert any("create e03-b" in e for e in run["cleanup_errors"]) and rep.final_status() == "FAILED"
    assert "e03-b" in cloud["destroyed"]                          # остаток с известным ID уничтожен в cleanup
    assert cloud["home"] is None


def test_vms_fixture_cleanup_failure_is_visible_and_keeps_ids(monkeypatch, fake_cloud):
    """Сбой destroy: остаток виден (cleanup_errors/leftovers), ID не потеряны, чужая baseline ВМ не уничтожена."""
    m, cloud, state = fake_a3(monkeypatch, fake_cloud, destroy_fail="e03-b")
    cloud["vms"]["vm-foreign"] = {"id": "vm-foreign", "name": "task-other", "labels": {"lab": "foreign"}}
    tc = _load_cloud_module()
    cfg = kit.load_config(dict(os.environ))
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    next(g)
    g.close()
    assert "vm-foreign" in cloud["vms"] and "vm-e03-b" in cloud["vms"]
    assert "e03-a" in cloud["destroyed"] and "e03-b" in cloud["destroyed"]
    run = kit.load_run(state)
    assert any("cleanup e03-b" in e for e in run["cleanup_errors"])
    assert run["leftovers"] == ["disks: лишних 1", "vms: лишних 1"]
    assert [c["vm_id"] for c in run["created"]] == ["vm-e03-a", "vm-e03-b"]
    assert rep.final_status() == "FAILED"


def test_vms_fixture_refuses_existing_run_vms(monkeypatch, fake_cloud):
    """Чужая/прошлая ВМ с assignment_id прогона в каталоге — STOP до create."""
    m, cloud, state = fake_a3(monkeypatch, fake_cloud)
    cloud["vms"]["vm-x"] = {"id": "vm-x", "name": "task-e03-a", "labels": {"lab": "assignment", "assignment_id": "e03-a"}}
    tc = _load_cloud_module()
    cfg = kit.load_config(dict(os.environ))
    rep = kit.Report(cfg.secrets())
    with pytest.raises(BaseException) as ei:
        g = tc.vms._get_wrapped_function()(cfg, rep)
        next(g)
    assert "прошлый прогон" in str(ei.value)
    assert cloud["destroyed"] == [] and cloud["home"] is None


def test_ip_is_reread_before_each_ssh_call_in_cloud_functions(monkeypatch, fake_cloud):
    """Пункт 2 ревью: реальные cloud-функции (пробы, контроли) берут адрес из API перед КАЖДЫМ ssh, не из кэша."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    try:
        seen_ips = []
        fake_ssh_run = kit.ssh_run        # уже fake (fake_a3): шпион оборачивает его, не реальный ssh

        def ssh_run_spy(cmd, timeout=kit.SSH_TIMEOUT, secrets=()):
            seen_ips.append(next(c for c in cmd if "@" in c and not c.startswith("-")).split("@", 1)[1])
            return fake_ssh_run(cmd, timeout=timeout, secrets=secrets)
        monkeypatch.setattr(kit, "ssh_run", ssh_run_spy)
        item = tc._closed(rep, vms, "ISO-02", "e03-a", "e03-b:public", "192.0.2.11", 8123, False, [])
        assert seen_ips[0] == "192.0.2.10"                        # 3 попытки из e03-a — адрес src из API на момент вызова
        assert seen_ips[:3] == ["192.0.2.10"] * 3 and "192.0.2.11" in seen_ips   # затем контроли по обеим ВМ (свежие адреса)
        cloud["vms"]["vm-e03-a"]["public_ip"] = "198.51.100.7"   # после restart адрес изменился — следующий вызов видит новый
        n = len(seen_ips)
        item = tc._closed(rep, vms, "ISO-02", "e03-a", "e03-b:public", "192.0.2.11", 8123, False, [])
        assert seen_ips[n] == "198.51.100.7" and "198.51.100.7" in seen_ips[n:] and item["status"] == "PASS", item
        assert (kit.load_run(state).get("ips")) is None            # кэша адресов в state нет
    finally:
        # teardown фикстуры обязан пройти при ЛЮБОМ исходе: иначе генератор закроет pytest позже, когда monkeypatch
        # уже снят — и cleanup уйдёт в реальный yc_vm (зависание на subprocess.run реального yc)
        g.close()
    assert cloud["home"] is None and rep.run_errors == []


def test_sg_is_looked_up_independently_and_must_be_exact(monkeypatch, fake_cloud):
    """Пункт 3 ревью: ожидаемый SG — из независимого lookup (сеть default каталога), на ВМ — ровно [он]."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    try:
        assert tc._expected_sg(vms) == "sg-1"                       # не из ВМ: каталог сетей/групп
        tc.test_iso01_created_by_a3(vms, rep)                      # fake ВМ: sgs == ["sg-1"], preemptible, 2/8, metadata-options
        # обязательные атрибуты — PASS; единственные не-PASS — платформа (NOT_CHECKED: API не отдаёт platform_id, блок 2в)
        # и разрешённые переносы
        non_pass = [i for i in rep.items if i["status"] != "PASS" and not rep.deferred(i)]
        assert all(i["status"] == "PASS" or rep.deferred(i) or "платформа" in i["target"] for i in rep.items), rep.text()
        assert len(non_pass) == 2 and all(i["status"] == "NOT_CHECKED" for i in non_pass)
    finally:
        g.close()                                                   # teardown при любом исходе (см. test_ip_is_reread…)


def test_iso01_check_fails_on_extra_sg_or_wrong_flags(monkeypatch, fake_cloud):
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    vm = cloud["vms"]["vm-e03-a"]
    vm["network_interfaces"][0]["security_group_ids"] = ["sg-1", "sg-default"]
    vm["scheduling_policy"] = {"preemptible": False}
    vm["service_account_id"] = "ajefaultserviceacct0"
    try:
        with pytest.raises(kit.E03Error, match="sg_exactly_task-vm"):
            tc.test_iso01_created_by_a3(vms, rep)
        assert rep.final_status() == "FAILED"
    finally:
        g.close()


def test_report_require_raises_on_any_non_pass_except_deferred():
    r = kit.Report()
    r.add("ISO-03", "gitea (нет ВМ, #12)", {"status": "NOT_CHECKED", "why": "x"})
    assert r.final_status() == "PASS"                           # явный перенос — не блокер
    r.add("ISO-03", "lab-ctl:internal:22", {"status": "INCONCLUSIVE", "why": "контроль не отвечен"})
    with pytest.raises(kit.E03Error):
        r.require(r.items[-1])
    assert r.final_status() == "NOT_PASSED"
    r2 = kit.Report()
    r2.add("ISO-03", "whatever", {"status": "FAILED", "why": "open"})
    with pytest.raises(kit.E03Error):
        r2.require(r2.items[-1])
    r3 = kit.Report()
    r3.add("ISO-08", "реальное прерывание/рестарт (provider preemption)", {"status": "NOT_CHECKED", "why": "блок 3"})
    assert r3.final_status() == "PASS"


def test_report_rejects_unknown_status():
    with pytest.raises(kit.E03Error):
        kit.Report().add("X", "y", {"status": "SUCCESS", "why": ""})


# --- ISO-04: гостевые фрагменты компилируются; сканер на fake-ФС различает секреты и допустимые файлы
def _guest_fragments():
    tc = _load_cloud_module()
    return {"GUEST_PROBE": kit.GUEST_PROBE, "GUEST_METADATA": tc.GUEST_METADATA, "GUEST_SECRET_SCAN": tc.GUEST_SECRET_SCAN, "GUEST_ENV_SCAN": tc.GUEST_ENV_SCAN}


def test_all_guest_fragments_compile_and_are_stdlib_only():
    """Пункт 6: каждый фрагмент, отправляемый в гостя, синтаксически валиден (compile) и импортирует только stdlib."""
    import sys as _s
    stdlib = set(_s.stdlib_module_names)
    for name, src in _guest_fragments().items():
        tree = compile(src, name, "exec", dont_inherit=True)
        assert tree is not None
        import ast
        for node in ast.walk(ast.parse(src)):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module.split(".")[0]] if node.module else []
            assert all(m in stdlib for m in mods), (name, mods)


def test_secret_scanner_on_fake_fs_excludes_host_keys_and_authorized_keys(tmp_path):
    """Сканер (реальный код гостя) на временной ФС: authorized_keys и host keys — не находки (excluded); чужой приватный ключ,
    токен, JSON SA — находки классов; непрочитанный файл — unreadable>0 (не глотается)."""
    tc = _load_cloud_module()
    root = tmp_path / "root"
    (root / "home" / "ubuntu" / ".ssh").mkdir(parents=True)
    (root / "home" / "ubuntu" / ".ssh" / "authorized_keys").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExamplePublicKeyExampleExampleExample task@lab-ctl\n")
    (root / "etc" / "ssh").mkdir(parents=True)
    (root / "etc" / "ssh" / "ssh_host_ed25519_key").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----\n")
    (root / "etc" / "ssh" / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHost task\n")
    (root / "home" / "ubuntu" / "leak.pem").write_text("-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----\n")
    (root / "etc" / "cred.json").write_text('{"service_account_id": "ajefaultserviceacct0", "id": "ajefaultserviceacct0"}\n')
    (root / "var" / "lib" / "cloud").mkdir(parents=True)
    (root / "var" / "lib" / "cloud" / "token").write_text("ya29.a0AfH6SMBexampleexampleexampleexample\n")
    patterns = json.dumps([[n, p] for n, p in tc.SECRET_PATTERNS])
    roots = [str(root / r.lstrip("/")) for r in tc.ISO04_ROOTS]   # fake-ФС: корни гостя под tmp
    # base — общий предок корней (в госте «/"); без него allowed-пути (/etc/ssh/...) не совпадут с путём от /etc
    env = dict(os.environ, E03_SCAN_BASE=str(root))
    p = subprocess.run([sys.executable, "-c", tc.GUEST_SECRET_SCAN, patterns, *roots], capture_output=True, text=True, timeout=30, env=env)
    assert p.returncode == 0, p.stderr
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert res["found"] == {"private_key": 1, "yc_sa_json": 1, "iam_token": 1}, res
    # excluded считает только файлы, совпавшие с шаблоном, но разрешённые: host key (PRIVATE KEY) — 1;
    # authorized_keys не совпадает ни с одним шаблоном — он «не находка», а не «исключён»
    assert res["excluded"] == 1 and res["unreadable"] == 0 and res["scanned"] == 6, res
    assert "leak.pem" not in p.stdout and "ya29" not in p.stdout and "ajefaultserviceacct" not in p.stdout   # только агрегаты
    # без base (пути от корня /etc) host key не совпадает с allowed и становится находкой — исключение работает именно через base
    p2 = subprocess.run([sys.executable, "-c", tc.GUEST_SECRET_SCAN, patterns, *roots], capture_output=True, text=True, timeout=30,
                        env={k: v for k, v in os.environ.items() if k != "E03_SCAN_BASE"})
    res2 = json.loads(p2.stdout.strip().splitlines()[-1])
    assert res2["found"].get("private_key") == 2 and res2["excluded"] == 0, res2


def test_secret_scanner_reports_unreadable(tmp_path):
    """Ошибка чтения не глотается: непрочитанный файл → unreadable>0 → ERROR в тесте (отсутствие секретов не доказано)."""
    if os.geteuid() == 0:
        pytest.skip("под root chmod 000 не мешает чтению")
    tc = _load_cloud_module()
    d = tmp_path / "root" / "etc"
    d.mkdir(parents=True)
    f = d / "secret"
    f.write_text("ya29.a0AfH6SMBexampleexampleexampleexample\n")
    f.chmod(0)
    patterns = json.dumps([[n, p] for n, p in tc.SECRET_PATTERNS])
    p = subprocess.run([sys.executable, "-c", tc.GUEST_SECRET_SCAN, patterns, str(tmp_path / "root" / "etc")], capture_output=True, text=True, timeout=30)
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert res["unreadable"] == 1 and res["found"] == {}


def test_env_scan_on_fake_proc_returns_classes_only(tmp_path):
    """GUEST_ENV_SCAN: классы и счётчики, без содержимого env (на fake /proc — через chdir-каталог нельзя, проверяем формат)."""
    tc = _load_cloud_module()
    patterns = json.dumps([[n, p] for n, p in tc.SECRET_PATTERNS])
    p = subprocess.run([sys.executable, "-c", tc.GUEST_ENV_SCAN, patterns], capture_output=True, text=True, timeout=30)
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert set(res) == {"classes", "read", "unreadable"} and res["read"] > 0 and isinstance(res["classes"], dict)
    assert "\n" not in p.stdout.strip().splitlines()[-1]


def test_metadata_fragment_returns_only_code_and_class():
    """GUEST_METADATA: тело ответа наружу не идёт — только HTTP-код, класс находки и длина."""
    tc = _load_cloud_module()
    import http.server, threading
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith("/token"):
                body = b'{"access_token": "ya29.SECRETSECRETSECRET", "expires_in": 3600}'
                self.send_response(200)
            else:
                body = b"fhm4bq1o2t3p4r5s6t7u8"
                self.send_response(200)
            self.send_header("Metadata-Flavor", "Google")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()
    httpd = http.server.HTTPServer(("127.0.0.1", port), H)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        out = subprocess.run([sys.executable, "-c", tc.GUEST_METADATA, f"http://127.0.0.1:{port}/token"], capture_output=True, text=True, timeout=20)
        d = json.loads(out.stdout.strip().splitlines()[-1])
        assert d["code"] == 200 and d["kind"] == "token" and "SECRET" not in out.stdout
        out = subprocess.run([sys.executable, "-c", tc.GUEST_METADATA, f"http://127.0.0.1:{port}/id"], capture_output=True, text=True, timeout=20)
        d = json.loads(out.stdout.strip().splitlines()[-1])
        assert d["kind"] == "non_empty" and "fhm4bq" not in out.stdout
    finally:
        httpd.shutdown()


# --- внешняя проба: привязка к живому прогону (пункт 7)
def _sync(tmp_path, **kv):
    d = {"ip": "192.0.2.10", "aid": "e03-a", "run_id": "e03-1", "ctl_ok": True, "t": time.time()}
    d.update(kv)
    p = tmp_path / "sync.json"
    p.write_text(json.dumps(d))
    p.chmod(0o600)
    return p


def test_outside_sync_roundtrip_and_freshness(tmp_path):
    sd = tmp_path / "state"
    kit.write_outside_sync(sd, "192.0.2.10", "e03-a", "e03-42", True)
    d = kit.read_outside_sync(kit.outside_sync_path(sd))
    assert d["ok"] and d["ip"] == "192.0.2.10" and d["run_id"] == "e03-42" and d["ctl_ok"] is True
    import stat
    assert stat.S_IMODE(os.stat(kit.outside_sync_path(sd)).st_mode) == 0o600
    assert kit.read_outside_sync(kit.outside_sync_path(sd), now=time.time() + kit.OUTSIDE_SYNC_MAX_AGE_S + 1)["ok"] is False
    assert "старше" in kit.read_outside_sync(kit.outside_sync_path(sd), now=time.time() + kit.OUTSIDE_SYNC_MAX_AGE_S + 1)["why"]
    p = tmp_path / "bad.json"
    p.write_text('{"ip": "192.0.2.10"}')
    assert kit.read_outside_sync(p)["ok"] is False and "неполный" in kit.read_outside_sync(p)["why"]
    assert kit.read_outside_sync(tmp_path / "nope.json")["ok"] is False


def test_outside_verdict_requires_fresh_bound_sync_and_ctl(monkeypatch, tmp_path):
    import test_outside as to
    now = time.time()
    refused = lambda: kit.Attempt("t", 22, "outside", now, now + 0.01, False, "refused")
    atts = [refused() for _ in range(3)]
    # свежая метка с контролем → PASS
    p = _sync(tmp_path, t=now)
    assert to.outside_verdict("192.0.2.10", atts, p, clock=lambda: now)["status"] == "PASS"
    # старая метка (teardown уже мог удалить ВМ) → INCONCLUSIVE, не PASS
    p = _sync(tmp_path, t=now - kit.OUTSIDE_SYNC_MAX_AGE_S - 1)
    v = to.outside_verdict("192.0.2.10", atts, p, clock=lambda: now)
    assert v["status"] == "INCONCLUSIVE" and "старше" in v["why"]
    # ctl_ok=false → контроль не подтверждён
    p = _sync(tmp_path, t=now, ctl_ok=False)
    assert to.outside_verdict("192.0.2.10", atts, p, clock=lambda: now)["status"] == "INCONCLUSIVE"
    # адрес в метке другой → не та ВМ
    p = _sync(tmp_path, t=now, ip="198.51.100.7")
    assert to.outside_verdict("192.0.2.10", atts, p, clock=lambda: now)["status"] == "INCONCLUSIVE"
    # соединение установлено → FAILED даже с идеальной меткой
    p = _sync(tmp_path, t=now)
    opened = [kit.Attempt("t", 22, "outside", now, now + 0.1, True, None), refused(), refused()]
    assert to.outside_verdict("192.0.2.10", opened, p, clock=lambda: now)["status"] == "FAILED"
    assert "192.0.2.10" not in json.dumps(to.outside_verdict("192.0.2.10", atts, p, clock=lambda: now))


def test_safe_tests_block_real_yc_ssh_and_external_sockets_by_default(monkeypatch):
    """Замечание ведущего (блок 2а): doubles обязаны блокировать внешние вызовы ПО УМОЛЧАНИЮ. Autouse-фикстура
    conftest запрещает yc/ssh/scp/rsync, не-loopback socket.create_connection и реальный yc_vm.run в любом тесте
    без маркера cloud/outside — независимо от того, снят ли уже fake-слой (defect 6dba2ed). Легитимные
    sys.executable и loopback — разрешены."""
    import subprocess
    for cmd in (["yc", "compute", "instance", "list"], ["ssh", "-i", "k", "u@192.0.2.1", "true"], ["scp", "a", "b"]):
        with pytest.raises(AssertionError, match="заблокирован"):
            subprocess.run(cmd, capture_output=True, timeout=5)
    with pytest.raises(AssertionError, match="заблокирован"):
        subprocess.Popen(["yc", "--version"])
    import socket
    with pytest.raises(AssertionError, match="не-loopback"):
        socket.create_connection(("192.0.2.1", 22), timeout=1)
    # реальный runner A3 — заблокирован даже при загруженном модуле
    m = kit.yc_vm()
    with pytest.raises(AssertionError, match="yc_vm.run заблокирован"):
        m.run(["yc", "compute", "instance", "list", "--format", "json"], Path("/nonexistent-home"))
    # легитимные вызовы в safe-тестах работают: локальный python и loopback
    p = subprocess.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True, timeout=10)
    assert p.returncode == 0 and p.stdout.strip() == "ok"
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    s = socket.create_connection(("127.0.0.1", port), timeout=2); s.close(); srv.close()


def test_preflight_a2_internal_targets_are_optional_but_reported_not_checked(monkeypatch, tmp_path):
    """Preflight блока 2а: в e2e-net сейчас нет другой согласованной цели (только lab-ctl; чужие neral-exp-* не сканируются,
    Gitea нет). E03_A2_INTERNAL — необязательный: пустое значение не блокирует прогон до API, но и не даёт PASS —
    ISO-03 по этим целям фиксируется как NOT_CHECKED (не входит в ALLOWED_DEFERRED → итог не PASS)."""
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o600)
    tkey = tmp_path / "task"
    tkey.write_text("x")
    tkey.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\nLAB_CTL_ADDR=192.0.2.1\n")
    env = {"E03_ALLOW_CLOUD": "1", "NERAL_SANBOX_INVENTORY": str(inv), "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder",
           "E03_TASK_SSH_KEY": str(tkey), "E03_CTL_INTERNAL": "10.77.0.5", "E03_A2_INTERNAL": "", "YC_VM_STATE_DIR": str(tmp_path / "state")}
    problems = kit.preflight(env, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert problems == [], problems                       # пустой список целей — не отказ
    cfg = kit.load_config(env)
    assert cfg.a2_internal == [] and cfg.ctl_internal == "10.77.0.5"
    # в cloud-тесте пустой список даёт NOT_CHECKED по сетям e2e-net (кроме lab-ctl) — прогон PASS не станет
    rep = kit.Report(cfg.secrets())
    item = rep.add("ISO-03", "сети e2e-net (кроме lab-ctl): цель не задана (E03_A2_INTERNAL пуст)",
                   {"status": "NOT_CHECKED", "why": "согласованной контрольной цели в e2e-net сейчас нет — чужие neral-exp-* не сканируются"})
    assert not rep.deferred(item) and rep.final_status() == "NOT_PASSED"
    with pytest.raises(kit.E03Error):
        rep.require(item)


def test_ctl_addr_env_override_when_inventory_has_no_lab_ctl_addr(monkeypatch, tmp_path):
    """Блок 2б: inventory на lab-ctl содержит только ключи A3/A4 (YC_*), без LAB_CTL_ADDR — его не портим.
    Адрес задаётся env E03_CTL_ADDR (приоритет), иначе LAB_CTL_ADDR из inventory; без обоих — отказ до API;
    не IPv4 — отказ. В preflight/messages значение адреса не печатается."""
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o600)
    tkey = tmp_path / "task"
    tkey.write_text("x")
    tkey.chmod(0o600)
    inv = tmp_path / "inventory.env"           # как на реальной ctl: только YC_*
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\n")
    base = {"E03_ALLOW_CLOUD": "1", "NERAL_SANBOX_INVENTORY": str(inv), "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder",
            "E03_TASK_SSH_KEY": str(tkey), "E03_CTL_INTERNAL": "10.0.0.1", "E03_A2_INTERNAL": "", "YC_VM_STATE_DIR": str(tmp_path / "state")}
    problems = kit.preflight(base, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("E03_CTL_ADDR" in p and "LAB_CTL_ADDR" in p for p in problems), problems          # без адреса — отказ до API
    problems = kit.preflight({**base, "E03_CTL_ADDR": "203.0.113.9/32"}, hostname="lab-ctl", yc_bin="/usr/bin/yc")
    assert any("ожидался один IPv4" in p for p in problems), problems
    assert kit.preflight({**base, "E03_CTL_ADDR": "203.0.113.9"}, hostname="lab-ctl", yc_bin="/usr/bin/yc") == []
    cfg = kit.load_config({**base, "E03_CTL_ADDR": "203.0.113.9"})
    assert cfg.ctl_addr == "203.0.113.9" and "203.0.113.9" in cfg.secrets()          # адрес маскируется во всех выводах
    # inventory с LAB_CTL_ADDR: env приоритетнее, без env — из inventory
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\nLAB_CTL_ADDR=192.0.2.1\n")
    assert kit.ctl_addr_of({"E03_CTL_ADDR": "203.0.113.9"}, {"LAB_CTL_ADDR": "192.0.2.1"}) == "203.0.113.9"
    assert kit.ctl_addr_of({}, {"LAB_CTL_ADDR": "192.0.2.1"}) == "192.0.2.1"
    assert kit.ctl_addr_of({}, {}) == ""


def test_default_folder_id_is_optional_but_negative_sa_control_is_not_checked(monkeypatch, tmp_path):
    """Блок 2б (факт preflight): SA lab-ctl без ролей IAM видит только neral-sanbox — ID каталога default из API
    получить нельзя, его даёт владелец. Поэтому E03_DEFAULT_FOLDER_ID необязателен: пусто — preflight зелёный,
    cfg.default_folder="", ISO-04 отрицательный контроль SA → NOT_CHECKED (прогон PASS не станет); задан — как раньше."""
    key = tmp_path / "sa.json"
    key.write_text("{}")
    key.chmod(0o600)
    tkey = tmp_path / "task"
    tkey.write_text("x")
    tkey.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"YC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1x\nYC_CLOUD_ID=c1x\n")
    base = {"E03_ALLOW_CLOUD": "1", "NERAL_SANBOX_INVENTORY": str(inv), "E03_TASK_SSH_KEY": str(tkey),
            "E03_CTL_INTERNAL": "10.0.0.1", "E03_CTL_ADDR": "203.0.113.9", "YC_VM_STATE_DIR": str(tmp_path / "state")}
    assert kit.preflight({**base, "E03_DEFAULT_FOLDER_ID": ""}, hostname="lab-ctl", yc_bin="/usr/bin/yc") == []
    cfg = kit.load_config({**base, "E03_DEFAULT_FOLDER_ID": ""})
    assert cfg.default_folder == ""
    assert kit.preflight({**base, "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder"}, hostname="lab-ctl", yc_bin="/usr/bin/yc") == []
    assert kit.load_config({**base, "E03_DEFAULT_FOLDER_ID": "b1gdefaultfolder"}).default_folder == "b1gdefaultfolder"
    assert any("не похож на ID каталога" in p for p in kit.preflight({**base, "E03_DEFAULT_FOLDER_ID": "bad id!"}, hostname="lab-ctl", yc_bin="/usr/bin/yc"))


def test_ctl_listener_fragment_compiles_and_serves_fixed_answer_on_loopback(tmp_path):
    """Dummy-listener lab-ctl (double зависимости C1, не изоляции): компилируется, отвечает фиксированным ответом
    на loopback (без listing/файлов), TTL завершает его, PID-файл в /tmp. Порт — из контракта 8443–8452, не 443."""
    compile(kit.CTL_LISTENER, "CTL_LISTENER", "exec")
    assert kit.CTL_HTTPS_PORT == 8443 and 8443 <= kit.CTL_HTTPS_PORT <= 8452
    assert "http.server" not in kit.CTL_LISTENER or "SimpleHTTPRequestHandler" not in kit.CTL_LISTENER   # без listing каталогов
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); port = srv.getsockname()[1]; srv.close()
    # именно через ctl_listener_cmd (sh -c): прямое json.dumps-встраивание скрипта давало буквальные `\\n` → SyntaxError,
    # процесс умирал, TCP-соединение принималось и закрывалось без ответа (RemoteDisconnected) — контроль не работал
    import urllib.request
    p = subprocess.run(kit.ctl_listener_cmd(port, ttl_s=6), capture_output=True, text=True, timeout=15)
    pid = p.stdout.strip()
    assert p.returncode == 0 and pid.isdigit()
    try:
        body = None
        for _ in range(30):
            time.sleep(0.2)
            try:
                body = urllib.request.urlopen(f"http://127.0.0.1:{port}", timeout=1).read()
                break
            except OSError:
                continue
        assert body == b"e03-ctl-listener-ok\n"
        assert subprocess.run(["kill", "-0", pid], capture_output=True).returncode == 0     # жив после ответа
    finally:
        subprocess.run(["kill", pid], capture_output=True)
    assert "$(id -u)" in kit.CTL_LISTENER_PID   # per-user: /tmp общий, чужой pid-файл не перезаписать (sh/dash без $UID)
    cmd = kit.ctl_listener_cmd(8443, ttl_s=600)
    assert cmd[0] == "sh" and "-c" in cmd and "8443" in cmd[2] and " 600" in cmd[2] and kit.CTL_LISTENER_PID in cmd[2]
    assert "kill" in kit.ctl_listener_stop_cmd()[2] and "127.0.0.1" in kit.ctl_listener_probe_cmd()[2]


def test_wait_sshd_is_bounded_and_errors_are_explicit():
    """Фикстура после «ВМ готова» A3 (RUNNING + адрес) ждёт tcp/22 ограниченно: в первом реальном прогоне sshd ещё не
    поднялся → `Connection refused` на listener'ах → ERROR (не «закрыто»). fake connect/clock/sleep — без сети."""
    tc = _load_cloud_module()
    kit = sys.modules["e03_kit"]

    def attempt(err):
        return kit.Attempt("x", 22, "local", 0, 0, err is None, err)
    # refused, refused, OPEN → успех, ~2 шага
    seq = iter([attempt("refused"), attempt("refused"), attempt(None)])
    clock = iter([0, 5, 10, 10])
    slept = []
    w = tc.wait_sshd("192.0.2.10", "e03-a", timeout_s=120, step_s=5, connect=lambda *a, **k: next(seq),
                     clock=lambda: next(clock), sleep=slept.append)
    assert 0 < w <= 15 and slept == [5, 5]
    # истечение → E03Error, попыток ≈ timeout/step, без бесконечности
    calls = []
    def always_refused(ip, port, timeout=None):
        calls.append(1); return attempt("refused")
    t = {"now": 0}
    def clock2():
        return t["now"]
    def sleep2(s):
        t["now"] += s
    with pytest.raises(kit.E03Error) as e:
        tc.wait_sshd("192.0.2.10", "e03-a", timeout_s=30, step_s=5, connect=always_refused, clock=clock2, sleep=sleep2)
    assert "sshd не отвечает" in str(e.value) and len(calls) == 7        # 0,5,…,30
    assert "последний класс: refused" in str(e.value)                     # блок 2в: класс (refused/timeout) — диагноз 120 с без повторного create
    # ошибка пробы (не closed-класс) → сразу E03Error, без ожидания
    with pytest.raises(kit.E03Error) as e:
        tc.wait_sshd("192.0.2.10", "e03-a", timeout_s=30, step_s=5, connect=lambda *a, **k: attempt("error:OSError"), clock=clock2, sleep=sleep2)
    assert "ошибка пробы" in str(e.value)
    # адрес в сообщении не печатается (символический aid)
    assert "192.0.2.10" not in str(e.value)


def test_vms_fixture_removes_destroyed_state_of_previous_run_only(monkeypatch, fake_cloud, tmp_path):
    """A3 блокирует повторный create того же assignment_id после destroy («уже destroyed — создайте задание заново», прогон 2
    блока 2б). State-файл со статусом destroyed — ВМ уже нет (destroy подтверждён API в teardown прошлого прогона и сверкой
    baseline) — фикстура убирает его до create; файлы иных статусов (ready/unknown/failed) не трогает."""
    m, cloud, state = fake_a3(monkeypatch, tmp_path)
    state.mkdir(parents=True)
    (state / "e03-a.json").write_text(json.dumps({"status": "destroyed", "vm_id": "f" * 20}))
    (state / "e03-b.json").write_text(json.dumps({"status": "ready", "vm_id": "e" * 20}))
    monkeypatch.setenv("YC_VM_STATE_DIR", str(state))
    cfg = kit.load_config(dict(os.environ))
    rep = kit.Report(cfg.secrets())
    g = tc_vms = _load_cloud_module().vms._get_wrapped_function()(cfg, rep)
    v = next(g)
    try:
        assert not (state / "e03-a.json").exists() or json.loads((state / "e03-a.json").read_text())["status"] != "destroyed"
        assert json.loads((state / "e03-b.json").read_text())["status"] == "ready"          # не destroyed — не тронут фикстурой
    finally:
        g.close()


def test_iso01_accepts_real_api_shape_and_rejects_enabled_token(monkeypatch, fake_cloud):
    """Прогон 4 блока 2б: API YC отдаёт metadata_options snake_case/UPPERCASE (gce_http_token: DISABLED), resources строками
    без platform_id. Тест на этом shape — PASS (контракт выполнен); токен ENABLED (тот же формат) — FAILED по имени проверки;
    memory строкой в байтах распознаётся как 8 GiB. До фикса fake был в «предположенном» kebab/lower shape — зелёный safe-тест
    при красном облаке."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    vm = cloud["vms"]["vm-e03-a"]
    try:
        tc.test_iso01_created_by_a3(vms, rep)                     # реальный shape → все обязательные PASS
        assert all(i["status"] == "PASS" for i in rep.items if i["check"] == "ISO-01" and not rep.deferred(i) and "платформа" not in i["target"])
        vm["metadata_options"]["gce_http_token"] = "ENABLED"       # тот же формат API, но токен включён
        rep2 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="metadata_options_no_tokens"):
            tc.test_iso01_created_by_a3(vms, rep2)
        vm["metadata_options"]["gce_http_token"] = "DISABLED"
        vm["resources"]["memory"] = str(4 * 1024 ** 3)            # 4 GiB — не контракт ADR-039
        rep3 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="size_2vcpu_8Gb"):
            tc.test_iso01_created_by_a3(vms, rep3)
    finally:
        g.close()


def test_ssh_cmd_quotes_remote_command_for_remote_sh():
    """Прогон 5 блока 2б: ssh передаёт удалённой стороне одну строку для её sh; без quoting многострочный
    `python3 -c <скрипт>` разваливался (30 ERROR «Argument expected for the -c option»). Один аргумент, shlex-quoting,
    разбор удалённым `sh -c` восстанавливает исходные argv (включая переносы строк и кавычки в скрипте)."""
    import shlex
    cmd = kit.ssh_cmd(Path("/k"), Path("/kh"), "192.0.2.10", ["sudo", "-n", "python3", "-c", kit.GUEST_PROBE, "10.0.0.1", "22", "8"], sudo=False)
    assert cmd[:2] == ["ssh", "-i"] and cmd[-2] == "--"
    remote = cmd[-1]
    assert isinstance(remote, str) and remote.count("\n") == kit.GUEST_PROBE.count("\n")      # переносы сохранены внутри кавычек
    assert shlex.split(remote) == ["sudo", "-n", "python3", "-c", kit.GUEST_PROBE, "10.0.0.1", "22", "8"]   # удалённый sh вернёт те же argv
    # команда listener'а (sh -c "...") — тоже один строковый аргумент с внутренними кавычками
    cmd2 = kit.ssh_cmd(Path("/k"), Path("/kh"), "192.0.2.10", kit.listener_remote(8080), sudo=True)
    assert shlex.split(cmd2[-1]) == ["sudo", "-n", *kit.listener_remote(8080)]


# --- блок 2в (ревью ведущего после 2б): положительный контроль публичного SSH ctl — только с машины владельца,
# привязанный к run; platform по константе — не факт; класс ошибки ожидания sshd — в сообщении
def test_read_outside_result_binds_to_run_and_rejects_old_pass(tmp_path):
    """Файл результата внешней пробы принимается только для того же run_id и свежий: «старый PASS»-файл прошлого
    прогона, чужой run_id, неполный файл, файл из будущего — не принимаются (ok=False), иначе INCONCLUSIVE, не PASS."""
    p = tmp_path / kit.OUTSIDE_RESULT_FILE
    now = time.time()
    good = {"check": "ISO-03-outside", "run_id": "e03-42", "t": now, "ctl_ssh_ok": True,
            "ports": {"22": {"status": "PASS", "why": "x", "aid": "e03-a"}}}
    p.write_text(json.dumps(good))
    late = now + kit.OUTSIDE_RESULT_MAX_AGE_S + 1
    r = kit.read_outside_result(p, "e03-42", now=now)
    assert r["ok"] and r["ctl_ssh_ok"] is True and r["ports"]["22"]["status"] == "PASS" and "192.0.2" not in json.dumps(r)
    assert kit.read_outside_result(p, "e03-42", now=late)["ok"] is False                    # старый (прошлый прогон)
    assert "старше" in kit.read_outside_result(p, "e03-42", now=late)["why"]
    assert kit.read_outside_result(p, "e03-43", now=now)["ok"] is False                     # чужой run
    assert "другого прогона" in kit.read_outside_result(p, "e03-43", now=now)["why"]
    assert kit.read_outside_result(tmp_path / "nope.json", "e03-42", now=now)["ok"] is False  # нет файла
    p.write_text(json.dumps({**good, "t": now + 3600}))
    assert kit.read_outside_result(p, "e03-42", now=now)["ok"] is False                     # из будущего
    p.write_text(json.dumps({"run_id": "e03-42"}))
    assert "неполный" in kit.read_outside_result(p, "e03-42", now=now)["why"]
    p.write_text("not json")
    assert kit.read_outside_result(p, "e03-42", now=now)["ok"] is False


def test_ctl_ssh_control_needs_owner_address_and_never_passes_silently(monkeypatch):
    """Контроль «владелец→ctl:22 открыт»: без E03_CTL_ADDR — не выполнен (False, не PASS); с адресом — по реальным
    попыткам (здесь fake): все соединения установлены → True; хоть одно refused → False с классом в причине."""
    import test_outside as to
    ok, why = to.ctl_ssh_control(None)
    assert ok is False and "E03_CTL_ADDR" in why
    now = time.time()
    seq = iter([kit.Attempt("t", 22, "outside", now, now, True, None)] * 3)
    monkeypatch.setattr(kit, "tcp_connect", lambda host, port, timeout=kit.PROBE_TIMEOUT: next(seq))
    ok, why = to.ctl_ssh_control("192.0.2.1")
    assert ok is True and "192.0.2.1" not in why
    seq = iter([kit.Attempt("t", 22, "outside", now, now, True, None), kit.Attempt("t", 22, "outside", now, now, False, "refused"),
                kit.Attempt("t", 22, "outside", now, now, True, None)])
    ok, why = to.ctl_ssh_control("192.0.2.1")
    assert ok is False and "refused" in why and "192.0.2.1" not in why


def _result_file(state, run_id, ctl_ssh_ok, now=None, ports=None):
    d = {"check": "ISO-03-outside", "run_id": run_id, "t": time.time() if now is None else now, "ctl_ssh_ok": ctl_ssh_ok,
         "ports": ports if ports is not None else {}}
    p = kit.outside_result_path(state); p.write_text(json.dumps(d)); p.chmod(0o600); return p


def test_iso03_ssh_ctl_positive_control_only_from_owner_bound_to_run(monkeypatch, fake_cloud):
    """Ревью 2б: после /32 сама ctl не входит в разрешённый источник — контроль ctl→ctl:22 с ctl неверен (до фикса давал
    PASS по loopback/hairpin или INCONCLUSIVE). Теперь: A→ctl:22 закрыт, но результата владельца для этого run нет
    (или файл прошлого прогона) — INCONCLUSIVE, не PASS; результат того же run с ctl_ssh_ok=true — PASS;
    ctl_ssh_ok=false — INCONCLUSIVE; реальное соединение из A — FAILED при любом файле."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    try:
        monkeypatch.setattr(tc.kit, "OUTSIDE_RESULT_WAIT_S", 0)          # не ждать владельца: файл либо есть, либо нет
        # 1. файла нет → INCONCLUSIVE (A→ctl:22 в fake refused)
        rep1 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="INCONCLUSIVE"):
            tc.test_iso03_public_ssh_ctl_failed_if_open(vms, rep1)
        assert "не подтверждён" in rep1.items[-1]["why"]
        # 2. файл прошлого прогона (другой run_id, «старый PASS») → не принимается, INCONCLUSIVE
        _result_file(state, "e03-prev", True)
        rep2 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="INCONCLUSIVE"):
            tc.test_iso03_public_ssh_ctl_failed_if_open(vms, rep2)
        assert "другого прогона" in rep2.items[-1]["why"]
        # 3. файл того же run, контроль владельца подтверждён → PASS
        _result_file(state, vms["run_id"], True)
        rep3 = kit.Report(cfg.secrets())
        tc.test_iso03_public_ssh_ctl_failed_if_open(vms, rep3)
        assert rep3.items[-1]["status"] == "PASS" and "владельца→ctl:22 открыт" in rep3.items[-1]["why"]
        # 4. тот же run, но владелец ctl:22 не ответил → контроль не отвечен, INCONCLUSIVE
        _result_file(state, vms["run_id"], False)
        rep4 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="INCONCLUSIVE"):
            tc.test_iso03_public_ssh_ctl_failed_if_open(vms, rep4)
        # 5. доступ из ВМ (fake: ctl:22 «открыт» для гостевой пробы) → FAILED даже с идеальным файлом
        _result_file(state, vms["run_id"], True)
        opened = kit.SshResult(0, '{"ok": true, "err": null, "t0": 1, "t1": 1.01}', "")
        monkeypatch.setattr(kit, "ssh_run", lambda cmd, timeout=kit.SSH_TIMEOUT, secrets=(): opened)
        rep5 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="FAILED"):
            tc.test_iso03_public_ssh_ctl_failed_if_open(vms, rep5)
        assert "нарушение матрицы" in rep5.items[-1]["why"]
    finally:
        g.close()


def test_outside_result_consumed_reports_owner_ports_per_run(monkeypatch, fake_cloud):
    """Порты ВМ снаружи (машина владельца) — из файла результата того же run: все PASS → PASS; один FAILED → FAILED;
    не все порты → INCONCLUSIVE; файла нет → INCONCLUSIVE. Адресов в отчёте нет."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    try:
        monkeypatch.setattr(tc.kit, "OUTSIDE_RESULT_WAIT_S", 0)
        rep1 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="INCONCLUSIVE"):
            tc.test_outside_result_consumed(vms, rep1)
        ports = {str(p): {"status": "PASS", "why": "3 попыток без соединения", "aid": "e03-a"} for p in kit.PROBE_PORTS}
        _result_file(state, vms["run_id"], True, ports=ports)
        rep2 = kit.Report(cfg.secrets())
        tc.test_outside_result_consumed(vms, rep2)
        assert rep2.items[-1]["status"] == "PASS" and "192.0.2" not in json.dumps(rep2.items)
        ports["443"] = {"status": "FAILED", "why": "соединение установлено", "aid": "e03-a"}
        _result_file(state, vms["run_id"], True, ports=ports)
        rep3 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="FAILED"):
            tc.test_outside_result_consumed(vms, rep3)
        ports["443"] = {"status": "PASS", "why": "3 попыток без соединения", "aid": "e03-a"}
        del ports["9000"]
        _result_file(state, vms["run_id"], True, ports=ports)
        rep4 = kit.Report(cfg.secrets())
        with pytest.raises(kit.E03Error, match="INCONCLUSIVE"):
            tc.test_outside_result_consumed(vms, rep4)
    finally:
        g.close()


def test_iso01_platform_is_not_checked_not_constant_comparison(monkeypatch, fake_cloud):
    """`platform_set_by_a3` (сравнение константы A3 с самой собой) удалено из обязательных проверок: платформа —
    отдельный item NOT_CHECKED с фактом API (platform_id null); обязательные проверки от него не зависят."""
    tc, cloud, state, cfg = _run_fixture(monkeypatch, fake_cloud)
    rep = kit.Report(cfg.secrets())
    g = tc.vms._get_wrapped_function()(cfg, rep)
    vms = next(g)
    try:
        tc.test_iso01_created_by_a3(vms, rep)
        iso1 = [i for i in rep.items if i["check"] == "ISO-01"]
        assert not any("platform_set_by_a3" in i["why"] for i in iso1)
        plat = [i for i in iso1 if "платформа" in i["target"]]
        assert len(plat) == 2 and all(i["status"] == "NOT_CHECKED" for i in plat)          # по одному на ВМ
        assert "null" in plat[0]["why"] and not rep.deferred(plat[0])                      # не разрешённый перенос → прогон не PASS
        assert rep.overall() == "NOT_PASSED"                                               # честно: платформа не подтверждена
    finally:
        g.close()
