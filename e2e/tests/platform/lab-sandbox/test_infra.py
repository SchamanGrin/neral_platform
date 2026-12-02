"""Сетевой контур Sandbox (`devops/servers/neral-sanbox/infra.py apply|status`) — без облака.

Фиктивный слой подменяет единственную точку запуска `yc` (`infra.run`): разбирает аргументы CLI и держит каталог
в памяти; `cloud['calls']` — журнал (аргументы каждого запуска). Правила фиктивный слой отдаёт в фактической форме
`yc --format json` (snake_case, `INGRESS`/`TCP` заглавными, `ports.from_port`/`to_port` строками,
`cidr_blocks.v4_cidr_blocks`) — иначе тест подтверждает фикцию, а не сверку. Проверяется: создание с нуля;
повторный `apply` без изменяющих вызовов; лишнее правило снимается, недостающее добавляется; `status` при
расхождении — код 3; чужие объекты (`default`-сеть, её подсети, посторонняя группа) не изменяются; без адреса
`lab-ctl` — отказ до первого обращения к API; ошибка CLI — ненулевой код, а не «тихий» успех.

Изоляция профиля (`test_profile_is_isolated_from_owner_config`) проверяется настоящим `infra.run` с подставным
`HOME` и реальным `yc` (если он есть в PATH — иначе пропуск): `yc config set` — локальная запись, облако не нужно;
конфиг «владельца» в подставном `HOME` должен остаться нетронутым, а запись уйти во временный каталог.
"""

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
INFRA_PY = HERE.parents[3] / "devops" / "servers" / "neral-sanbox" / "infra.py"
CTL = "203.0.113.7"                                     # документационный адрес lab-ctl (RFC 5737)
WANTED = [("ingress", "tcp", 22, 22, (f"{CTL}/32",), (), (), None),
          ("ingress", "tcp", 443, 443, (f"{CTL}/32",), (), (), None),
          ("egress", "any", None, None, ("0.0.0.0/0",), (), (), None)]
STRANGERS = ("n-default", "s-default-a", "g-other", "r-other")


def load_infra(monkeypatch, tmp_path):
    """Модуль infra.py с фиктивным `yc`. inventory.env — во временном каталоге, ключ — файл 600 (содержимое фиктивное)."""
    spec = importlib.util.spec_from_file_location("neral_sanbox_infra", INFRA_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neral_sanbox_infra", mod)
    spec.loader.exec_module(mod)
    key = tmp_path / "sa.json"                                     # фиктивный ключ формата SA (не настоящий): реальному yc config set нужен JSON-файл
    key.write_text(json.dumps({"id": "fake-id", "service_account_id": "fake-sa", "created_at": "2026-01-01T00:00:00Z",
                               "key_algorithm": "RSA_2048", "public_key": "PUBSTUB", "private_key": "PRIVSTUB"}))
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"LAB_CTL_ADDR={CTL}\nYC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1\nYC_CLOUD_ID=c1\n")
    cloud = {"seq": 100, "calls": [], "fail": None,
             "networks": {"n-default": {"id": "n-default", "name": "default", "v4_cidr_blocks": ["10.128.0.0/16"]}},
             "subnets": {"s-default-a": {"id": "s-default-a", "name": "default-a", "network_id": "n-default",
                                         "zone_id": "ru-central1-a", "v4_cidr_blocks": ["10.128.0.0/24"]}},
             "groups": {"g-other": {"id": "g-other", "name": "someone-else", "network_id": "n-default", "rules": [
                 {"id": "r-other", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
                  "ports": {"from_port": "22", "to_port": "22"}, "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []},
                  "security_group_id": "g-other", "description": "чужое"}]}},
             "home": None}

    def opt(a, name):
        return a[a.index(name) + 1] if name in a else None

    def find(store, **kw):
        return next((o for o in store.values() if all(o.get(k) == v for k, v in kw.items())), None)

    def run(cmd, home):
        cloud["calls"].append(list(cmd))
        if cloud["fail"]:
            raise RuntimeError(cloud["fail"])
        assert cmd[0] == "yc" and cmd[-2:] == ["--format", "json"], cmd
        a = cmd[1:-2]
        if a[:2] == ["config", "set"]:
            return ""
        if a[:3] == ["vpc", "network", "list"]:
            return json.dumps(list(cloud["networks"].values()))
        if a[:3] == ["vpc", "network", "create"]:
            cloud["seq"] += 1
            n = {"id": f"n{cloud['seq']}", "name": a[3], "description": opt(a, "--description")}
            cloud["networks"][n["id"]] = n
            return json.dumps(n)
        if a[:3] == ["vpc", "subnet", "list"]:
            return json.dumps(list(cloud["subnets"].values()))
        if a[:3] == ["vpc", "subnet", "create"]:
            cloud["seq"] += 1
            s = {"id": f"s{cloud['seq']}", "name": a[3], "network_id": opt(a, "--network-id"), "zone_id": opt(a, "--zone"),
                 "v4_cidr_blocks": [opt(a, "--range")]}
            cloud["subnets"][s["id"]] = s
            return json.dumps(s)
        if a[:3] == ["vpc", "security-group", "list"]:
            return json.dumps(list(cloud["groups"].values()))
        if a[:3] == ["vpc", "security-group", "create"]:
            cloud["seq"] += 1
            g = {"id": f"g{cloud['seq']}", "name": a[3], "network_id": opt(a, "--network-id"), "rules": []}
            cloud["groups"][g["id"]] = g
            return json.dumps(g)
        if a[:3] == ["vpc", "security-group", "get"]:
            return json.dumps(find(cloud["groups"], id=opt(a, "--id")))
        if a[:3] == ["vpc", "security-group", "update-rules"]:
            g = find(cloud["groups"], id=opt(a, "--id"))
            for i, x in enumerate(a):
                if x == "--delete-rule-id":
                    g["rules"] = [r for r in g["rules"] if r["id"] != a[i + 1]]
                elif x == "--add-rule":
                    kv = dict(p.split("=", 1) for p in a[i + 1].split(","))
                    # форма ответа CLI (VPC SecurityGroupRule, snake_case, заглавные, порты строками) — как в реальном `get`
                    r = {"id": f"r{len(cloud['calls'])}", "direction": kv["direction"].upper(),
                         "protocol_name": kv["protocol"].upper(), "protocol_number": {"tcp": "6", "udp": "17", "icmp": "1"}.get(kv["protocol"], "-1"),
                         "cidr_blocks": {"v4_cidr_blocks": kv["v4-cidrs"].split(","), "v6_cidr_blocks": []}}
                    if "from-port" in kv:
                        r["ports"] = {"from_port": kv["from-port"], "to_port": kv["to-port"]}
                    g["rules"].append(r)
            return json.dumps(g)
        raise AssertionError(f"неожиданный вызов yc: {a}")

    monkeypatch.setattr(mod, "run", run)
    monkeypatch.setenv("NERAL_SANBOX_INVENTORY", str(inv))
    return mod, cloud


def cli(mod, *argv):
    return mod.main([sys.argv[0], *argv])


def changing(cloud, since=0):
    """Изменяющие вызовы после журнала позиции `since`: всё кроме list/get и настройки профиля."""
    return [c for c in cloud["calls"][since:]
            if not (c[1:3] == ["config", "set"] or (len(c) > 3 and c[3] in ("list", "get")))]


def group_rules(cloud):
    g = task_vm(cloud)
    return {r_key(r) for r in g["rules"]}


def task_vm(cloud):
    return next(g for g in cloud["groups"].values() if g["name"] == "task-vm")


def r_key(r):
    """Независимая нормализация фактической формы (не импорт rule_key — иначе тест сравнивает функцию саму с собой)."""
    p = r.get("ports") or {}
    c = r.get("cidr_blocks") or {}
    return (r["direction"].lower(), r["protocol_name"].lower(), int(p["from_port"]) if p.get("from_port") else None,
            int(p["to_port"]) if p.get("to_port") else None, tuple(sorted(c.get("v4_cidr_blocks") or [])),
            tuple(sorted(c.get("v6_cidr_blocks") or [])),
            tuple(sorted([r["security_group_id"]] if r.get("security_group_id") else [])), r.get("predefined_target"))


def snapshot(cloud):
    return json.dumps({k: cloud[k] for k in ("networks", "subnets", "groups")}, sort_keys=True)


def test_apply_from_scratch_then_idempotent(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    assert cli(mod, "status") == 3, "пустой каталог — расхождение"
    assert not changing(cloud), "status ничего не создаёт"
    assert cli(mod, "apply") == 0
    assert sorted(n["name"] for n in cloud["networks"].values()) == ["default", "sandbox-net"]
    net = next(n["id"] for n in cloud["networks"].values() if n["name"] == "sandbox-net")
    subs = sorted((s["name"], s["zone_id"], s["v4_cidr_blocks"][0], s["network_id"]) for s in cloud["subnets"].values())
    assert subs == [("default-a", "ru-central1-a", "10.128.0.0/24", "n-default"),
                    ("sandbox-a", "ru-central1-a", "10.10.1.0/24", net),
                    ("sandbox-b", "ru-central1-b", "10.10.2.0/24", net),
                    ("sandbox-d", "ru-central1-d", "10.10.3.0/24", net)]
    g = task_vm(cloud)
    assert g["network_id"] == net and group_rules(cloud) == set(WANTED)
    assert cli(mod, "status") == 0
    before, n = snapshot(cloud), len(cloud["calls"])
    assert cli(mod, "apply") == 0
    assert changing(cloud, n) == [], "повторный apply на неизменённом облаке — только чтение"
    assert snapshot(cloud) == before


def test_apply_fixes_rules_and_status_detects_drift(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cli(mod, "apply")
    g = task_vm(cloud)
    g["rules"] = [r for r in g["rules"] if (r.get("ports") or {}).get("to_port") != "443"]        # недостающее
    g["rules"] += [                                                                                 # лишние — фактическая форма
        {"id": "r-bad", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
         "ports": {"from_port": "22", "to_port": "22"}, "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}},
        {"id": "r-wide", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
         "ports": {"from_port": "22", "to_port": "443"}, "cidr_blocks": {"v4_cidr_blocks": [f"{CTL}/32"], "v6_cidr_blocks": []}},
        {"id": "r-self", "direction": "INGRESS", "protocol_name": "ANY", "protocol_number": "-1",
         "security_group_id": g["id"]},
        {"id": "r-icmp", "direction": "INGRESS", "protocol_name": "ICMP", "protocol_number": "1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}},
        {"id": "r-dup", "direction": "EGRESS", "protocol_name": "ANY", "protocol_number": "-1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}},
        {"id": "r-ipv6", "direction": "EGRESS", "protocol_name": "ANY", "protocol_number": "-1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": ["::/0"]}},   # наш egress, но с v6 — другой ключ
    ]
    assert cli(mod, "status") == 3, "расхождение — ненулевой код"
    n = len(cloud["calls"])
    assert cli(mod, "status") == 3 and not changing(cloud, n), "status ничего не меняет"
    assert cli(mod, "apply") == 0
    ops = [c for c in cloud["calls"][n:] if c[3] == "update-rules"]
    assert sorted(o[o.index("--delete-rule-id") + 1] for o in ops if "--delete-rule-id" in o) == \
        ["r-bad", "r-dup", "r-icmp", "r-ipv6", "r-self", "r-wide"]
    added = [o[o.index("--add-rule") + 1] for o in ops if "--add-rule" in o]
    assert added == [f"direction=ingress,protocol=tcp,from-port=443,to-port=443,v4-cidrs={CTL}/32"]
    assert group_rules(cloud) == set(WANTED)
    assert cli(mod, "status") == 0


def test_strangers_untouched(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    before = {k: json.dumps(cloud[s][k], sort_keys=True) for s, k in (("networks", "n-default"), ("subnets", "s-default-a"),
                                                                     ("groups", "g-other"))}
    cli(mod, "apply")
    g = task_vm(cloud)
    g["rules"].append({"id": "r-x", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
                       "ports": {"from_port": "80", "to_port": "80"}, "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}})
    cli(mod, "apply")
    after = {k: json.dumps(cloud[s][k], sort_keys=True) for s, k in (("networks", "n-default"), ("subnets", "s-default-a"),
                                                                    ("groups", "g-other"))}
    assert before == after, "чужие сеть, подсеть и группа не изменены и не удалены"
    touched = [c for c in cloud["calls"] if any(x in c for x in STRANGERS)]
    assert touched == [], "к чужим объектам — ни одного адресного вызова"
    assert sorted(cloud["groups"]) == ["g-other", g["id"]]


def test_cli_error_is_not_swallowed(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cloud["fail"] = "PERMISSION_DENIED"
    for cmd in ("apply", "status"):
        with pytest.raises(SystemExit) as e:
            cli(mod, cmd)
        assert e.value.code == 2
    assert cli(mod, "bogus") == 2


def test_refuses_without_ctl_address_before_any_api_call(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    inv = Path(os.environ["NERAL_SANBOX_INVENTORY"])
    for bad in ("", "lab-ctl.example", f"{CTL}/32", "203.0.113.999"):
        inv.write_text(f"LAB_CTL_ADDR={bad}\nYC_SA_KEY_FILE={tmp_path / 'sa.json'}\nYC_FOLDER_ID=f1\nYC_CLOUD_ID=c1\n")
        cloud["calls"].clear()
        with pytest.raises(SystemExit) as e:
            cli(mod, "apply")
        assert e.value.code == 2 and not cloud["calls"], f"LAB_CTL_ADDR={bad!r}: отказ до обращения к API"
    for missing in ("YC_SA_KEY_FILE", "YC_FOLDER_ID", "YC_CLOUD_ID"):
        inv.write_text(f"LAB_CTL_ADDR={CTL}\nYC_FOLDER_ID=f1\nYC_CLOUD_ID=c1\n".replace(missing + "=", ""))
        cloud["calls"].clear()
        with pytest.raises(SystemExit) as e:
            cli(mod, "apply")
        assert e.value.code == 2 and not cloud["calls"], f"без {missing}: отказ до обращения к API"


def test_profile_is_isolated_from_owner_config(monkeypatch, tmp_path):
    """Настоящий `infra.run` (без подмены) + реальный `yc`: `config set` — локальная запись в <HOME>/.config/yandex-cloud/.
    Домашний каталог «владельца» — подставной (tmp_path), реальный ~ не трогается. Проверяем, что запись ушла во
    временный HOME, а конфиг «владельца» не создан и не изменён — старая проверка (по YC_CONFIG_PATH и числу config set)
    проходила и без изоляции."""
    yc = shutil.which("yc")
    if not yc:
        pytest.skip("yc CLI нет в PATH — изоляцию профиля проверить нечем")
    owner = tmp_path / "owner-home"                        # подставной «владелец» с уже существующим конфигом
    owner_cfg = owner / ".config" / "yandex-cloud" / "config.yaml"
    owner_cfg.parent.mkdir(parents=True)
    owner_cfg.write_text("profiles:\n  default:\n    folder-id: owner-folder\n")
    before = owner_cfg.read_bytes()
    monkeypatch.setenv("HOME", str(owner))                 # run() заменяет HOME на временный каталог; исходное окружение — «владелец»
    key = tmp_path / "sa.json"                              # фиктивный ключ формата SA — как в load_infra, но без фиктивного yc
    key.write_text(json.dumps({"id": "fake-id", "service_account_id": "fake-sa", "created_at": "2026-01-01T00:00:00Z",
                               "key_algorithm": "RSA_2048", "public_key": "PUBSTUB", "private_key": "PRIVSTUB"}))
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"LAB_CTL_ADDR={CTL}\nYC_SA_KEY_FILE={key}\nYC_FOLDER_ID=f1\nYC_CLOUD_ID=c1\n")
    real = importlib.util.spec_from_file_location("neral_sanbox_infra_real", INFRA_PY)
    real_mod = importlib.util.module_from_spec(real)
    real.loader.exec_module(real_mod)
    home = real_mod.yc_home()
    try:
        real_mod.yc_profile(real_mod.run, home, real_mod.check_inv(real_mod.load_inventory(inv)))
        written = home / ".config" / "yandex-cloud" / "config.yaml"
        assert written.is_file(), "конфиг должен уйти во временный HOME"
        assert "owner-folder" not in written.read_text() and "folder-id: f1" in written.read_text(), "записан наш профиль, не владельца"
    finally:
        shutil.rmtree(home, ignore_errors=True)
    assert owner_cfg.read_bytes() == before, "конфиг «владельца» изменён — изоляции нет"
    assert not list((owner / ".config" / "yandex-cloud").glob("logs/*yc_config*")), "yc писал лог в HOME владельца"


def test_foreign_subnet_with_our_name_is_not_recreated(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cloud["subnets"]["s-foreign"] = {"id": "s-foreign", "name": "sandbox-a", "network_id": "n-default",
                                     "zone_id": "ru-central1-a", "v4_cidr_blocks": ["10.99.0.0/24"]}
    with pytest.raises(SystemExit) as e:
        cli(mod, "apply")
    assert e.value.code == 2
    assert not [c for c in cloud["calls"] if len(c) > 3 and c[3] in ("create", "update-rules")], \
        "чужую подсеть с нашим именем не пересоздаём и рядом ничего не строим"
    assert cloud["subnets"]["s-foreign"]["v4_cidr_blocks"] == ["10.99.0.0/24"]
    assert "sandbox-net" not in [n["name"] for n in cloud["networks"].values()]
    n = len(cloud["calls"])
    assert cli(mod, "status") == 3 and not changing(cloud, n), "только фатальная проблема — тоже расхождение"
