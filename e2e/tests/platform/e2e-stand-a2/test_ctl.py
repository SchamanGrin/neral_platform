"""Управляющая ВМ lab-ctl (`a2.py ctl-*`, паспорт devops/servers/lab-ctl): правила группы — без облака.

Логика `ctl_group` гоняется на фиктивном API: нужные правила есть, повторный запуск ничего не меняет, лишние
входящие снимаются, адрес владельца меняется только через пересоздание ssh-правила, группа `e2e-ssh` не затронута,
а без адреса владельца команда отказывает без единого обращения к API.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
A2_PY = HERE.parents[2] / "stand" / "a2" / "a2.py"      # e2e/stand/a2/a2.py


def load_a2(monkeypatch):
    """Модуль a2.py с фиктивным API: группы в памяти, `cloud['calls']` — журнал (метод, путь)."""
    spec = importlib.util.spec_from_file_location("a2_ctl", A2_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "a2_ctl", mod)
    spec.loader.exec_module(mod)
    cloud = {"groups": {}, "seq": 0, "calls": []}

    def call(method, path, body=None, ok=(200, 201, 202, 204)):
        cloud["calls"].append((method, path.split("?")[0]))
        parts = path.strip("/").split("/")
        if method == "GET" and parts == ["security-groups"]:
            return list(cloud["groups"].values())
        if method == "GET" and parts[0] == "security-groups" and len(parts) == 2:
            return cloud["groups"][int(parts[1])]
        if method == "POST" and len(parts) == 1 and parts[0] == "security-groups":
            cloud["seq"] += 1
            cloud["groups"][cloud["seq"]] = {"id": cloud["seq"], "name": body["name"], "project_id": 1, "rules": []}
            return dict(cloud["groups"][cloud["seq"]])
        if method == "POST" and len(parts) == 3 and parts[2] == "rules":
            cloud["seq"] += 1
            r = {"id": cloud["seq"], "direction": "ingress", "protocol": body["protocol"],
                 "port_range_min": str(body["port_min"]), "port_range_max": str(body["port_max"]),
                 "remote_ip_prefix": body["remote_ip"]}      # как в ответе API: remote_ip_prefix
            cloud["groups"][int(parts[1])]["rules"].append(r)
            return dict(r)
        if method == "DELETE" and len(parts) == 4 and parts[2] == "rules":
            g = cloud["groups"][int(parts[1])]
            g["rules"] = [r for r in g["rules"] if r["id"] != int(parts[3])]
            return None
        raise AssertionError(f"неожиданный вызов {method} {path}")

    class Fake:
        project = 1

        def call(self, method, path, body=None, ok=(200, 201, 202, 204)):
            return call(method, path, body, ok)

        def groups(self):
            return list(cloud["groups"].values())

    monkeypatch.setattr(mod, "A2", Fake)
    return mod, Fake(), cloud


def ingress(cloud, gid=1):
    return [(r["protocol"], r["port_range_min"], r["port_range_max"], r.get("remote_ip_prefix", r.get("remote_ip")))
            for r in cloud["groups"][gid]["rules"] if r["direction"] == "ingress"]


def test_ctl_group_creates_wanted_rules(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7")
    mod.cmd_ctl_infra(a)
    assert sorted(ingress(cloud)) == [("tcp", "22", "22", "203.0.113.7"), ("tcp", "8443", "8452", "0.0.0.0/0")]


def test_ctl_group_idempotent_and_follows_owner_address(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7")
    mod.cmd_ctl_infra(a)
    n = len(cloud["calls"])
    mod.cmd_ctl_infra(a)
    assert [c for c in cloud["calls"][n:] if c[0] != "GET"] == [], "повтор на неизменённом облаке — только чтение"
    # чужое входящее (tcp 22 от всех) снимается; адрес владельца изменился — ssh-правило заменяется
    cloud["groups"][1]["rules"].append({"id": 900, "direction": "ingress", "protocol": "tcp",
                                        "port_range_min": "22", "port_range_max": "22", "remote_ip": "0.0.0.0/0"})
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.8")
    mod.cmd_ctl_infra(a)
    assert sorted(ingress(cloud)) == [("tcp", "22", "22", "203.0.113.8"), ("tcp", "8443", "8452", "0.0.0.0/0")]


def test_ctl_group_removes_rule_with_wider_port_range(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7")
    mod.cmd_ctl_infra(a)
    # в группе лежит правило с тем же протоколом/remote/нижним портом, но верхний порт шире нужного (Б1)
    cloud["groups"][1]["rules"].append({"id": 910, "direction": "ingress", "protocol": "tcp",
                                        "port_range_min": "8443", "port_range_max": "9000", "remote_ip": "0.0.0.0/0"})
    mod.cmd_ctl_infra(a)
    assert sorted(ingress(cloud)) == [("tcp", "22", "22", "203.0.113.7"), ("tcp", "8443", "8452", "0.0.0.0/0")]
    assert ("DELETE", "/security-groups/1/rules/910") in cloud["calls"], "широкое правило снимается"


def test_ctl_group_reads_rules_as_returned_by_api(monkeypatch):
    """Ответ API отдаёт адрес правила в `remote_ip_prefix` (проверено в блоке 2): повтор на таком правиле — только чтение."""
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7")
    mod.cmd_ctl_infra(a)
    # ответ API в форме облака (фиктивный API уже отдаёт remote_ip_prefix) + egress «any» IPv4/IPv6
    cloud["groups"][1]["rules"] += [
        {"id": 920, "direction": "egress", "ethertype": "IPv4", "protocol": "any", "port_range_min": "0",
         "port_range_max": "65535", "remote_ip_prefix": "0.0.0.0/0"},
        {"id": 921, "direction": "egress", "ethertype": "IPv6", "protocol": "any", "port_range_min": "0",
         "port_range_max": "65535", "remote_ip_prefix": "::/0"}]
    n = len(cloud["calls"])
    mod.cmd_ctl_infra(a)
    assert [c for c in cloud["calls"][n:] if c[0] != "GET"] == [], "повтор — только чтение, правил не добавляет и не снимает"
    assert sorted(ingress(cloud)) == [("tcp", "22", "22", "203.0.113.7"), ("tcp", "8443", "8452", "0.0.0.0/0")]


def test_ctl_group_never_touches_e2e_ssh(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7")
    cloud["groups"].update({7: {"id": 7, "name": "e2e-ssh", "project_id": 1, "rules": [
        {"id": 70, "direction": "ingress", "protocol": "tcp", "port_range_min": "22", "port_range_max": "22",
         "remote_ip": "0.0.0.0/0"}]}})
    mod.cmd_ctl_infra(a)
    mod.cmd_ctl_infra(a)
    assert ingress(cloud, 7) == [("tcp", "22", "22", "0.0.0.0/0")], "e2e-ssh не трогается"
    assert not any(c[1].endswith("/7") or "/7/" in c[1] for c in cloud["calls"])


def test_ctl_group_requires_owner_address(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.delenv("LAB_CTL_SSH_FROM", raising=False)
    with pytest.raises(SystemExit) as e:
        mod.cmd_ctl_infra(a)
    assert e.value.code == 2
    assert not cloud["calls"], "без адреса владельца — ни одного обращения к API"
