"""ВМ Gitea (`a2.py gitea-*`, паспорт devops/servers/gitea): правила группы, идентичность и безопасный отказ — без облака.

Логика `gitea_group`/`cmd_gitea_create`/`cmd_gitea_delete` гоняется на фиктивном API: публично только 443,
ssh только с адреса владельца /32 (CIDR шире /32 — отказ до API), чужие группы не трогаются, имя `gitea`
не переопределяется, state id пишется сразу, повтор при существующем имени отказывает до создания,
delete — только по state id + имя + комментарий принадлежности.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
A2_PY = HERE.parents[2] / "stand" / "a2" / "a2.py"      # e2e/stand/a2/a2.py


def load_a2(monkeypatch, servers=None):
    """Модуль a2.py с фиктивным API: группы в памяти, `cloud['calls']` — журнал (метод, путь, тело)."""
    spec = importlib.util.spec_from_file_location("a2_gitea", A2_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "a2_gitea", mod)
    spec.loader.exec_module(mod)
    cloud = {"groups": {7: {"id": 7, "name": "e2e-ssh", "project_id": 1, "rules": []}},
            "seq": 100, "calls": [], "servers": list(servers or []), "posts": []}
    tariffs = {"services": [{"slug": "openstack-vm", "tariffs": [{"name": "m1.2small", "id": "t-m12"}]}]}
    images = {"families": {"ubuntu": {"versions": [{"name": "Ubuntu 24.04", "id": "img-2404"}]}}}

    def call(method, path, body=None, ok=(200, 201, 202, 204)):
        cloud["calls"].append((method, path.split("?")[0], body))
        parts = path.strip("/").split("/")
        if method == "GET" and parts == ["security-groups"]:
            return list(cloud["groups"].values())
        if method == "GET" and parts[0] == "security-groups" and len(parts) == 2:
            return cloud["groups"][int(parts[1])]
        if method == "POST" and len(parts) == 1 and parts[0] == "security-groups":
            cloud["seq"] += 1
            cloud["groups"][cloud["seq"]] = {"id": cloud["seq"], "name": body["name"], "project_id": 1,
                                             "description": body.get("description", ""), "rules": []}
            return dict(cloud["groups"][cloud["seq"]])
        if method == "POST" and len(parts) == 3 and parts[2] == "rules":
            cloud["seq"] += 1
            r = {"id": cloud["seq"], "direction": "ingress", "protocol": body["protocol"],
                 "port_range_min": str(body["port_min"]), "port_range_max": str(body["port_max"]),
                 "remote_ip_prefix": body["remote_ip"]}
            cloud["groups"][int(parts[1])]["rules"].append(r)
            return dict(r)
        if method == "DELETE" and len(parts) == 4 and parts[2] == "rules":
            g = cloud["groups"][int(parts[1])]
            g["rules"] = [r for r in g["rules"] if r["id"] != int(parts[3])]
            return None
        if method == "GET" and parts == ["servers"]:
            return list(cloud["servers"])
        if method == "GET" and parts == ["tariffs"]:
            return tariffs
        if method == "GET" and parts == ["images"]:
            return images
        if method == "GET" and parts == ["resources"]:
            return {"volume_types": [{"id": "ssd", "cinder_type": "ssd"}]}
        if method == "GET" and parts == ["ssh-keys"]:
            return [{"id": 11, "name": "neral-e2e-test-vm"}]
        if method == "POST" and parts == ["servers"]:
            cloud["posts"].append(body)
            raise mod.StandError("A2 API POST /…: нет связи (TimeoutError)")      # потерянный ответ
        raise AssertionError(f"неожиданный вызов {method} {path}")

    class Fake:
        project = 1

        def call(self, method, path, body=None, ok=(200, 201, 202, 204)):
            return call(method, path, body, ok)

        def groups(self):
            return list(cloud["groups"].values())

        def servers(self):
            return list(cloud["servers"])

        def server(self, sid):    # как A2.server: ВМ по id или None (нужно monkeypatch в test_gitea_delete…)
            return next((s for s in cloud["servers"] if str(s.get("id")) == str(sid)), None)

        def networks(self):
            return [{"name": "e2e-net", "openstack_network_id": "net-1", "project_id": 1}]

    monkeypatch.setattr(mod, "A2", Fake)
    return mod, Fake(), cloud


def gid(cloud, name):
    return next(g["id"] for g in cloud["groups"].values() if g["name"] == name)


def ingress(cloud, gid=1):
    return [(r["protocol"], r["port_range_min"], r["port_range_max"], r.get("remote_ip_prefix", r.get("remote_ip")))
            for r in cloud["groups"][gid]["rules"] if r["direction"] == "ingress"]


def test_gitea_group_443_public_ssh_owner_only(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    mod.cmd_gitea_infra(a)
    assert sorted(ingress(cloud, gid(cloud, "gitea"))) == [("tcp", "22", "22", "203.0.113.7/32"), ("tcp", "443", "443", "0.0.0.0/0")]


def test_gitea_group_requires_owner_slash32_before_api(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    for bad in ("", "203.0.113.7", "203.0.113.0/24", "0.0.0.0/0", "2001:db8::1/128", "203.0.113.7/33"):
        monkeypatch.setenv("GITEA_SSH_FROM", bad)
        with pytest.raises(SystemExit) as e:
            mod.cmd_gitea_infra(a)
        assert e.value.code == 2
    assert not cloud["calls"], "без адреса /32 — ни одного обращения к API"


def test_gitea_group_idempotent_removes_wider_rules_and_keeps_others(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    cloud["groups"][7]["rules"] = [
        {"id": 70, "direction": "ingress", "protocol": "tcp", "port_range_min": "22", "port_range_max": "22",
         "remote_ip": "0.0.0.0/0"}]
    cloud["groups"][8] = {"id": 8, "name": "lab-ctl", "project_id": 1, "rules": [
        {"id": 80, "direction": "ingress", "protocol": "tcp", "port_range_min": "8443", "port_range_max": "8452",
         "remote_ip_prefix": "0.0.0.0/0"}]}
    mod.cmd_gitea_infra(a)
    g = gid(cloud, "gitea")
    n = len(cloud["calls"])
    mod.cmd_gitea_infra(a)
    assert [c for c in cloud["calls"][n:] if c[0] != "GET"] == [], "повтор — только чтение"
    cloud["groups"][g]["rules"] += [
        {"id": 910, "direction": "ingress", "protocol": "tcp", "port_range_min": "443", "port_range_max": "8443",
         "remote_ip_prefix": "0.0.0.0/0"},
        {"id": 911, "direction": "ingress", "protocol": "tcp", "port_range_min": "3000", "port_range_max": "3000",
         "remote_ip_prefix": "0.0.0.0/0"},
        {"id": 912, "direction": "egress", "ethertype": "IPv4", "protocol": "any", "port_range_min": "0",
         "port_range_max": "65535", "remote_ip_prefix": "0.0.0.0/0"}]
    mod.cmd_gitea_infra(a)
    assert sorted(ingress(cloud, gid(cloud, "gitea"))) == [("tcp", "22", "22", "203.0.113.7/32"), ("tcp", "443", "443", "0.0.0.0/0")]
    assert ("DELETE", f"/security-groups/{g}/rules/910") in [(c[0], c[1]) for c in cloud["calls"]]
    assert ("DELETE", f"/security-groups/{g}/rules/911") in [(c[0], c[1]) for c in cloud["calls"]]
    assert ingress(cloud, 7) == [("tcp", "22", "22", "0.0.0.0/0")]
    assert ingress(cloud, 8) == [("tcp", "8443", "8452", "0.0.0.0/0")]
    assert not any(c[1].endswith("/7") or c[1].endswith("/8") or "/7/" in c[1] or "/8/" in c[1] for c in cloud["calls"])


def test_ctl_behavior_unchanged_by_shared_helper(monkeypatch):
    """ctl-* пользуется общей ensure_group с прежними правилами: 8443–8452 и адрес владельца как был (CIDR допустим)."""
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.0/24")
    monkeypatch.setenv("GITEA_SSH_FROM", "198.51.100.1/32")
    mod.cmd_ctl_infra(a)
    mod.cmd_gitea_infra(a)
    gitea_gid = next(g["id"] for g in cloud["groups"].values() if g["name"] == "gitea")
    ctl_gid = next(g["id"] for g in cloud["groups"].values() if g["name"] == "lab-ctl")
    assert sorted(ingress(cloud, gitea_gid)) == [("tcp", "22", "22", "198.51.100.1/32"), ("tcp", "443", "443", "0.0.0.0/0")]
    assert sorted(ingress(cloud, ctl_gid)) == [("tcp", "22", "22", "203.0.113.0/24"), ("tcp", "8443", "8452", "0.0.0.0/0")]


def test_gitea_create_body_and_state_before_patch(monkeypatch, tmp_path):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    mod.cmd_gitea_infra(a)                              # группа gitea уже есть: create только читает её
    posts = []
    real_call = a.call

    def call(method, path, body=None, ok=(200, 201, 202, 204)):
        if method == "GET":
            cloud["calls"].append((method, path, None))
            return real_call(method, path, body, ok)     # группа/тариф/образ/ключ — только чтение
        if method == "POST" and path == "/servers":
            posts.append(body)
            return {"id": 4242}
        if method == "PATCH" and path == "/servers/4242":
            posts.append(("PATCH", body))
            assert (tmp_path / "id").read_text() == "4242", "id в state — сразу после ответа, до PATCH"
            return {}
        raise AssertionError(f"неожиданный вызов {method} {path}")
    monkeypatch.setattr(a, "call", call)
    mod.cmd_gitea_create(a, tmp_path)
    body = posts[0]
    assert body["hostname"] == "gitea" and body["tariff_id"] == "t-m12" and body["username"] == "e2e"
    assert body["extra_disks"] == [{"size_gb": 40, "volume_type_id": "ssd"}]
    assert body["security_group_ids"] == [gid(cloud, "gitea")] and body["assign_public_ip"] is True and body["password_auth"] is False
    assert body["ssh_key_ids"] == [11]
    assert posts[1] == ("PATCH", {"name": "gitea", "comment": mod.GITEA_VM_COMMENT})
    assert (tmp_path / "name").read_text() == "gitea"


def test_gitea_create_refuses_existing_name_before_create(monkeypatch, tmp_path):
    mod, a, cloud = load_a2(monkeypatch, servers=[{"id": 5, "name": "gitea", "status": "active"}])
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    with pytest.raises(mod.StandError):
        mod.cmd_gitea_create(a, tmp_path)
    assert cloud["posts"] == [] and not (tmp_path / "id").exists()


def test_gitea_create_lost_response_writes_nothing_twice(monkeypatch, tmp_path):
    """Потерянный ответ POST — StandError; повтор с уже существующим именем не создаёт снова (см. предыдущий тест)."""
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    with pytest.raises(mod.StandError):
        mod.cmd_gitea_create(a, tmp_path)
    assert len(cloud["posts"]) == 1
    assert not (tmp_path / "id").exists() and not (tmp_path / "name").exists()


def test_gitea_delete_requires_state_id_and_identity(monkeypatch, tmp_path):
    mod, a, cloud = load_a2(monkeypatch)
    deleted = []
    monkeypatch.setattr(mod, "delete_server", lambda a_, sid, label: deleted.append(sid))

    # без state — отказ без поиска по имени
    with pytest.raises(mod.StandError, match="state"):
        mod.cmd_gitea_delete(a, tmp_path)
    assert deleted == [] and not cloud["calls"]

    (tmp_path / "id").write_text("777")
    for srv in ({"id": 777, "name": "lab-ctl", "comment": "lab-ctl: управляющая ВМ, без срока"},
                {"id": 777, "name": "gitea", "comment": "чужой комментарий"},
                {"id": 777, "name": "e2e-gitea-x", "comment": mod.GITEA_VM_COMMENT}):
        monkeypatch.setattr(a, "server", lambda sid, s=srv: s)
        with pytest.raises(mod.StandError, match="не наша"):
            mod.cmd_gitea_delete(a, tmp_path)
        assert deleted == [] and (tmp_path / "id").exists()

    monkeypatch.setattr(a, "server", lambda sid: None)
    with pytest.raises(mod.StandError, match="не найдена"):
        mod.cmd_gitea_delete(a, tmp_path)

    monkeypatch.setattr(a, "server", lambda sid: {"id": 777, "name": "gitea", "comment": mod.GITEA_VM_COMMENT})
    mod.cmd_gitea_delete(a, tmp_path)
    assert deleted == ["777"] and not (tmp_path / "id").exists()


def test_gitea_vm_name_has_no_e2e_prefix_and_reaper_ignores(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    assert mod.GITEA_VM_NAME == "gitea"
    cloud["servers"].append({"id": 1, "name": "gitea", "status": "active", "power_state": "on",
                             "created_at": "2000-01-01T00:00:00Z", "comment": mod.GITEA_VM_COMMENT})
    monkeypatch.setattr(mod, "delete_server", lambda *x: pytest.fail("reap не должен трогать gitea"))
    mod.cmd_reap(a)


# --- круг ревью 1: чужая/неоднозначная группа и потерянный ответ create
def test_gitea_group_foreign_same_name_group_is_not_touched(monkeypatch):
    """Группа `gitea` без маркера в description — чужая: STOP до мутаций, её правила не правятся."""
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    cloud["groups"][9] = {"id": 9, "name": "gitea", "project_id": 1, "description": "someone else",
                          "rules": [{"id": 90, "direction": "ingress", "protocol": "tcp", "port_range_min": "22",
                                     "port_range_max": "22", "remote_ip_prefix": "0.0.0.0/0"}]}
    with pytest.raises(mod.StandError, match="чужая"):
        mod.cmd_gitea_infra(a)
    mut = [c for c in cloud["calls"] if c[0] != "GET"]
    assert mut == []
    assert ingress(cloud, 9) == [("tcp", "22", "22", "0.0.0.0/0")]


def test_gitea_group_duplicate_names_stop_before_mutation(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    for i in (10, 11):
        cloud["groups"][i] = {"id": i, "name": "gitea", "project_id": 1, "description": mod.GITEA_GROUP_DESC, "rules": []}
    with pytest.raises(mod.StandError, match="неоднозначно"):
        mod.cmd_gitea_infra(a)
    assert [c for c in cloud["calls"] if c[0] != "GET"] == []


def test_gitea_group_ours_is_converged_and_marker_preserved(monkeypatch):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    cloud["groups"][12] = {"id": 12, "name": "gitea", "project_id": 1, "description": mod.GITEA_GROUP_DESC,
                           "rules": [{"id": 120, "direction": "ingress", "protocol": "tcp", "port_range_min": "3000",
                                      "port_range_max": "3000", "remote_ip_prefix": "0.0.0.0/0"}]}
    mod.cmd_gitea_infra(a)
    assert sorted(ingress(cloud, 12)) == [("tcp", "22", "22", "203.0.113.7/32"), ("tcp", "443", "443", "0.0.0.0/0")]
    assert ("DELETE", "/security-groups/12/rules/120") in [(c[0], c[1]) for c in cloud["calls"]]


def test_gitea_create_lost_response_blocks_second_call_without_post(monkeypatch, tmp_path):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    with pytest.raises(mod.StandError):
        mod.cmd_gitea_create(a, tmp_path)
    assert len(cloud["posts"]) == 1
    assert (tmp_path / mod.GITEA_CREATE_INTENT).exists() and not (tmp_path / "id").exists()
    n = len(cloud["calls"])
    with pytest.raises(mod.StandError, match="повтор запрещён"):
        mod.cmd_gitea_create(a, tmp_path)
    assert len(cloud["posts"]) == 1, "второй вызов — без POST"
    assert cloud["calls"][n:] == [], "второй вызов — вообще без обращений к API"


def test_gitea_create_success_removes_intent_and_refuses_second_create(monkeypatch, tmp_path):
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("GITEA_SSH_FROM", "203.0.113.7/32")
    mod.cmd_gitea_infra(a)
    real_call = a.call

    def call(method, path, body=None, ok=(200, 201, 202, 204)):
        if method == "POST" and path == "/servers":
            assert (tmp_path / mod.GITEA_CREATE_INTENT).exists(), "intent записан до запроса"
            return {"id": 4242}
        if method == "PATCH" and path == "/servers/4242":
            return {}
        return real_call(method, path, body, ok)
    monkeypatch.setattr(a, "call", call)
    mod.cmd_gitea_create(a, tmp_path)
    assert not (tmp_path / mod.GITEA_CREATE_INTENT).exists() and (tmp_path / "id").read_text() == "4242"
    with pytest.raises(mod.StandError, match="уже есть id"):
        mod.cmd_gitea_create(a, tmp_path)


def test_ctl_group_behaviour_for_foreign_same_name_unchanged(monkeypatch):
    """ctl-* не меняется: lab-ctl и дальше берёт первую одноимённую группу (вне рамок этого круга)."""
    mod, a, cloud = load_a2(monkeypatch)
    monkeypatch.setenv("LAB_CTL_SSH_FROM", "203.0.113.7/32")
    cloud["groups"][8] = {"id": 8, "name": "lab-ctl", "project_id": 1, "description": "whatever", "rules": []}
    mod.cmd_ctl_infra(a)
    assert sorted(ingress(cloud, 8)) == [("tcp", "22", "22", "203.0.113.7/32"), ("tcp", "8443", "8452", "0.0.0.0/0")]
