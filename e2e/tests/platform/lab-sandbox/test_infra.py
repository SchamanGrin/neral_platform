"""Сетевой контур Sandbox (`devops/servers/neral-sanbox/infra.py apply|status`) — без облака.

Фиктивный слой подменяет единственную точку запуска `yc` (`infra.run`): разбирает аргументы CLI и держит каталог
в памяти; `cloud['calls']` — журнал (аргументы каждого запуска). Фиктивный каталог повторяет реальный `neral-sanbox`
(ADR-038): одна авто-созданная сеть `default` с четырьмя подсетями (`ru-central1-a`, `d`, `e`, `f`) и группой по
умолчанию `default-sg`. Правила фиктивный слой отдаёт в фактической форме `yc --format json` (snake_case,
`INGRESS`/`TCP` заглавными, `ports.from_port`/`to_port` строками, `cidr_blocks.v4_cidr_blocks`) — иначе тест
подтверждает фикцию, а не сверку. Создание сети и подсетей фиктивным слоем не поддерживается вовсе — такой вызов
падает как «неожиданный». Проверяется: `apply` создаёт только группу; повторный `apply` без изменяющих вызовов;
лишнее правило снимается, недостающее добавляется; `status` при расхождении — код 3; сеть и подсети каталога,
`default-sg` и посторонняя группа не изменяются и не удаляются; без сети/подсетей — расхождение, а не создание;
две сети — ошибка, а не выбор; без адреса `lab-ctl` — отказ до первого обращения к API; ошибка CLI — ненулевой код,
а не «тихий» успех; временный `HOME` удаляется и после успеха, и по ошибке.

Изоляция профиля (`test_profile_is_isolated_from_owner_config`) проверяется настоящим `infra.run` с подставным
`HOME` и реальным `yc` (если он есть в PATH — иначе пропуск): `yc config set` — локальная запись, облако не нужно;
конфиг «владельца» в подставном `HOME` должен остаться нетронутым, запись уйти во временный каталог, а каталог —
удалиться по выходе из `yc_session`.

Вывод не раскрывает данные окружения: адрес `lab-ctl`, CIDR подсетей каталога, ID объектов, каталога и облака, путь ключа и
inventory не попадают ни в stdout, ни в stderr — при `status`, drift/`apply`, правилах с целью-группой (Self и чужой) и ошибке CLI;
цель правила печатается ролью, ошибка CLI — командой, кодом выхода и кодом gRPC. Сырой stderr `yc` не передаётся: проверено
и с настоящим `run` на фиктивном процессе (`spawn`, `test_cli_stderr_is_not_passed_through`).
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
FOLDER, CLOUD = "f1do-not-print", "c1do-not-print"      # фиктивные ID каталога и облака — не должны попасть в вывод
SUBNET_CIDRS = ("10.128.0.0/24", "10.130.0.0/24", "10.131.0.0/24", "10.132.0.0/24")   # подсети каталога по зонам a/d/e/f
FOREIGN_CIDR = "198.51.100.0/24"                        # чужой CIDR в лишнем правиле (RFC 5737)
WANTED = [("ingress", "tcp", 22, 22, (f"{CTL}/32",), (), (), None),
          ("ingress", "tcp", 443, 443, (f"{CTL}/32",), (), (), None),
          ("egress", "any", None, None, ("0.0.0.0/0",), (), (), None)]
STRANGERS = ("n-default", "s-default-a", "s-default-d", "s-default-e", "s-default-f", "g-default-sg", "g-other")
ANY_RULE = {"protocol_name": "ANY", "protocol_number": "-1", "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": ["::/0"]}}


def default_catalog():
    """Авто-созданное содержимое каталога `neral-sanbox` — как его отдаёт `yc --format json` (ID фиктивные)."""
    nets = {"n-default": {"id": "n-default", "name": "default", "description": "Auto-created network", "folder_id": "f1",
                          "v4_cidr_blocks": None}}
    subs = {}
    for zone, cidr in zip("adef", SUBNET_CIDRS):
        sid = f"s-default-{zone}"
        subs[sid] = {"id": sid, "name": f"default-ru-central1-{zone}", "network_id": "n-default", "zone_id": f"ru-central1-{zone}",
                     "v4_cidr_blocks": [cidr]}
    sg_rules = [dict(ANY_RULE, id="r-sg-in", direction="INGRESS", security_group_id="g-default-sg", description="Allow all ingress"),
                dict(ANY_RULE, id="r-sg-out", direction="EGRESS", security_group_id="g-default-sg", description="Allow all egress")]
    groups = {"g-default-sg": {"id": "g-default-sg", "name": "default-sg-n-default", "network_id": "n-default",
                               "default_for_network": True, "rules": sg_rules},
              "g-other": {"id": "g-other", "name": "someone-else", "network_id": "n-default", "rules": [
                  {"id": "r-other", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
                   "ports": {"from_port": "22", "to_port": "22"}, "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []},
                   "security_group_id": "g-other", "description": "чужое"}]}}
    return nets, subs, groups


def load_infra(monkeypatch, tmp_path, fake_run=True):
    """Модуль infra.py с фиктивным `yc`. inventory.env — во временном каталоге, ключ — файл 600 (содержимое фиктивное).
    `fake_run=False` оставляет настоящий `run` — для проверки вывода ошибок на фиктивном процессе (`spawn`)."""
    spec = importlib.util.spec_from_file_location("neral_sanbox_infra", INFRA_PY)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neral_sanbox_infra", mod)
    spec.loader.exec_module(mod)
    key = tmp_path / "sa.json"                                     # фиктивный ключ формата SA (не настоящий): реальному yc config set нужен JSON-файл
    key.write_text(json.dumps({"id": "fake-id", "service_account_id": "fake-sa", "created_at": "2026-01-01T00:00:00Z",
                               "key_algorithm": "RSA_2048", "public_key": "PUBSTUB", "private_key": "PRIVSTUB"}))
    key.chmod(0o600)
    inv = tmp_path / "inventory.env"
    inv.write_text(f"LAB_CTL_ADDR={CTL}\nYC_SA_KEY_FILE={key}\nYC_FOLDER_ID={FOLDER}\nYC_CLOUD_ID={CLOUD}\n")
    nets, subs, groups = default_catalog()
    cloud = {"seq": 100, "calls": [], "fail": None, "home": None, "networks": nets, "subnets": subs, "groups": groups}

    def opt(a, name):
        return a[a.index(name) + 1] if name in a else None

    def find(store, **kw):
        return next((o for o in store.values() if all(o.get(k) == v for k, v in kw.items())), None)

    def run(cmd, home):
        cloud["calls"].append(list(cmd))
        cloud["home"] = home
        if cloud["fail"]:
            raise mod.yc_error(cmd, 1, cloud["fail"], "")       # отказ CLI — как настоящий run: без сырого stderr в выводе
        assert cmd[0] == "yc" and cmd[-2:] == ["--format", "json"], cmd
        a = cmd[1:-2]
        if a[:2] == ["config", "set"]:
            return ""
        if a[:3] == ["vpc", "network", "list"]:
            return json.dumps(list(cloud["networks"].values()))
        if a[:3] == ["vpc", "subnet", "list"]:
            return json.dumps(list(cloud["subnets"].values()))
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
                    # реальный CLI 1.29.0 отвергает спека без портов (проверено в блоке 2): для ANY нужно port=any
                    if "from-port" not in kv and "port" not in kv:
                        raise mod.yc_error(cmd, 1, "ERROR: for rule spec port or [from/to]-port fields is required", "")
                    # форма ответа CLI (VPC SecurityGroupRule, snake_case, заглавные, порты строками) — как в реальном `get`
                    r = {"id": f"r{len(cloud['calls'])}", "direction": kv["direction"].upper(),
                         "protocol_name": kv["protocol"].upper(), "protocol_number": {"tcp": "6", "udp": "17", "icmp": "1"}.get(kv["protocol"], "-1"),
                         "cidr_blocks": {"v4_cidr_blocks": kv["v4-cidrs"].split(","), "v6_cidr_blocks": []}}
                    if "from-port" in kv:
                        r["ports"] = {"from_port": kv["from-port"], "to_port": kv["to-port"]}
                    g["rules"].append(r)
            return json.dumps(g)
        raise AssertionError(f"неожиданный вызов yc: {a}")      # в том числе network/subnet create — их больше нет

    if fake_run:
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


def strangers(cloud):
    return {sid: json.dumps(cloud[store][sid], sort_keys=True) for store, sid in
            (("networks", "n-default"), ("subnets", "s-default-a"), ("subnets", "s-default-d"),
             ("subnets", "s-default-e"), ("subnets", "s-default-f"), ("groups", "g-default-sg"), ("groups", "g-other"))}


def secrets(tmp_path, cloud, *extra) -> list[str]:
    """Что не должно попасть ни в stdout, ни в stderr: адрес lab-ctl, CIDR подсетей каталога, ID объектов каталога (и нашей группы),
    ID каталога и облака, путь ключа и inventory (оба — в tmp_path)."""
    ids = [o["id"] for store in ("networks", "subnets", "groups") for o in cloud[store].values()]
    return [CTL, *SUBNET_CIDRS, FOLDER, CLOUD, str(tmp_path), *ids, *extra]


def shown(capsys) -> str:
    c = capsys.readouterr()
    return c.out + c.err


def assert_safe(text, tmp_path, cloud, *extra) -> None:
    for s in secrets(tmp_path, cloud, *extra):
        assert s not in text, f"в вывод попали данные окружения: {s!r}"


def test_apply_creates_only_group_then_idempotent(monkeypatch, tmp_path, capsys):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    strangers_before = strangers(cloud)
    assert cli(mod, "status") == 3, "группы нет — расхождение"
    text = shown(capsys)
    assert "сеть каталога: default" in text and "подсеть default-ru-central1-a: ru-central1-a" in text and "status: РАСХОЖДЕНИЕ" in text
    assert_safe(text, tmp_path, cloud)
    assert not changing(cloud), "status ничего не создаёт"
    assert not cloud["home"].exists(), "временный HOME удалён после status"
    assert cli(mod, "apply") == 0
    text = shown(capsys)
    assert "группа task-vm: создана" in text and "добавлено правило ingress tcp22 → lab-ctl" in text
    assert_safe(text, tmp_path, cloud)
    assert not cloud["home"].exists(), "временный HOME удалён после apply"
    g = task_vm(cloud)
    assert g["network_id"] == "n-default" and group_rules(cloud) == set(WANTED)
    assert [c[3] for c in changing(cloud)] == ["create"] + ["update-rules"] * 3, \
        "apply создал только группу и её 3 правила — ни сети, ни подсетей"
    assert [n["name"] for n in cloud["networks"].values()] == ["default"], "своя сеть не создаётся"
    assert cli(mod, "status") == 0
    text = shown(capsys)
    for line in ("правило: ingress tcp22 → lab-ctl", "правило: ingress tcp443 → lab-ctl", "правило: egress any → любой адрес", "status: совпадает"):
        assert line in text, line
    assert_safe(text, tmp_path, cloud)                        # в том числе ID созданной группы
    before, n = snapshot(cloud), len(cloud["calls"])
    assert cli(mod, "apply") == 0
    assert changing(cloud, n) == [], "повторный apply на неизменённом облаке — только чтение"
    assert snapshot(cloud) == before
    assert strangers(cloud) == strangers_before


def test_apply_fixes_rules_and_status_detects_drift(monkeypatch, tmp_path, capsys):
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
        {"id": "r-sg", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",              # цель — чужая группа: ID не печатается
         "ports": {"from_port": "80", "to_port": "80"}, "security_group_id": "g-other"},
        {"id": "r-icmp", "direction": "INGRESS", "protocol_name": "ICMP", "protocol_number": "1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}},
        {"id": "r-sub", "direction": "EGRESS", "protocol_name": "TCP", "protocol_number": "6",               # CIDR подсети каталога — только зона
         "ports": {"from_port": "443", "to_port": "443"}, "cidr_blocks": {"v4_cidr_blocks": [SUBNET_CIDRS[0]], "v6_cidr_blocks": []}},
        {"id": "r-foreign", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",           # посторонний CIDR — «другой CIDR»
         "ports": {"from_port": "22", "to_port": "22"}, "cidr_blocks": {"v4_cidr_blocks": [FOREIGN_CIDR], "v6_cidr_blocks": []}},
        {"id": "r-dup", "direction": "EGRESS", "protocol_name": "ANY", "protocol_number": "-1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}},
        {"id": "r-ipv6", "direction": "EGRESS", "protocol_name": "ANY", "protocol_number": "-1",
         "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": ["::/0"]}},   # наш egress, но с v6 — другой ключ
    ]
    assert cli(mod, "status") == 3, "расхождение — ненулевой код"
    text = shown(capsys)
    for line in ("правило: ingress tcp22 → lab-ctl", "правило: egress any → любой адрес",
                 "правило лишнее: ingress tcp22 → любой адрес", "правило лишнее: ingress tcp22-443 → lab-ctl",
                 "правило лишнее: ingress any → Self", "правило лишнее: ingress tcp80 → другая группа безопасности",
                 "правило лишнее: ingress icmp → любой адрес", "правило лишнее: egress tcp443 → подсеть каталога ru-central1-a",
                 "правило лишнее: ingress tcp22 → другой CIDR", "правило лишнее: egress any → любой адрес, IPv6",
                 "правила не хватает: ingress tcp443 → lab-ctl"):
        assert line in text, line
    assert_safe(text, tmp_path, cloud, FOREIGN_CIDR)
    n = len(cloud["calls"])
    assert cli(mod, "status") == 3 and not changing(cloud, n), "status ничего не меняет"
    assert_safe(shown(capsys), tmp_path, cloud, FOREIGN_CIDR)
    assert cli(mod, "apply") == 0
    text = shown(capsys)
    assert "группа task-vm: снято лишнее правило ingress tcp22 → любой адрес" in text
    assert "группа task-vm: добавлено правило ingress tcp443 → lab-ctl" in text
    assert_safe(text, tmp_path, cloud, FOREIGN_CIDR)
    ops = [c for c in cloud["calls"][n:] if c[3] == "update-rules"]
    assert sorted(o[o.index("--delete-rule-id") + 1] for o in ops if "--delete-rule-id" in o) == \
        ["r-bad", "r-dup", "r-foreign", "r-icmp", "r-ipv6", "r-self", "r-sg", "r-sub", "r-wide"]
    added = [o[o.index("--add-rule") + 1] for o in ops if "--add-rule" in o]
    assert added == [f"direction=ingress,protocol=tcp,from-port=443,to-port=443,v4-cidrs={CTL}/32"]
    assert group_rules(cloud) == set(WANTED)
    assert cli(mod, "status") == 0
    assert_safe(shown(capsys), tmp_path, cloud, FOREIGN_CIDR)


def test_rule_spec_form_matches_real_cli(monkeypatch, tmp_path, capsys):
    """Исходящая спека `--add-rule` — в форме, которую принимает реальный CLI 1.29.0 (проверено в блоке 2): ANY — с `port=any`,
    иначе CLI отвергает правило; tcp — диапазоном from-port/to-port. Fake отвергает то же, что и облако (в `run`)."""
    mod, cloud = load_infra(monkeypatch, tmp_path)
    assert cli(mod, "apply") == 0, "спека ANY без port=any — облако отвергает, здесь должно пройти"
    specs = [c[c.index("--add-rule") + 1] for c in cloud["calls"] if "--add-rule" in c]
    assert specs == [f"direction=ingress,protocol=tcp,from-port=22,to-port=22,v4-cidrs={CTL}/32",
                     f"direction=ingress,protocol=tcp,from-port=443,to-port=443,v4-cidrs={CTL}/32",
                     "direction=egress,protocol=any,port=any,v4-cidrs=0.0.0.0/0"]
    g = task_vm(cloud)
    g["rules"] = [r for r in g["rules"] if r["direction"] != "EGRESS"]          # egress нужно добавить — спека ANY
    cloud["calls"].clear()
    monkeypatch.setattr(mod, "add_rule_args", lambda rule: ["--add-rule", f"direction={rule[0]},protocol={rule[1]},v4-cidrs={rule[4][0]}"])
    with pytest.raises(SystemExit) as e:
        cli(mod, "apply")
    text = shown(capsys)
    assert e.value.code == 2 and "ОШИБКА: yc vpc security-group update-rules: код 1" in text, \
        "fake отвергает ANY без port — как облако; старая спека (без port) здесь падает"
    assert "port or [from/to]-port" not in text, "сырой stderr CLI в вывод не передаётся"


def test_strangers_untouched(monkeypatch, tmp_path):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    before = strangers(cloud)
    cli(mod, "apply")
    g = task_vm(cloud)
    g["rules"].append({"id": "r-x", "direction": "INGRESS", "protocol_name": "TCP", "protocol_number": "6",
                       "ports": {"from_port": "80", "to_port": "80"}, "cidr_blocks": {"v4_cidr_blocks": ["0.0.0.0/0"], "v6_cidr_blocks": []}})
    cli(mod, "apply")
    assert strangers(cloud) == before, "сеть, её подсети, default-sg и чужая группа не изменены и не удалены"
    # сеть каталога законно указывается при создании группы (--network-id); адресовать чужие объекты иначе нельзя
    touched = [c for c in cloud["calls"] if any(x in c[4:] for x in STRANGERS if x != "n-default")
               or ("n-default" in c and c[3] not in ("create",))]
    assert touched == [], "к чужим объектам — ни одного адресного вызова"
    assert sorted(cloud["groups"]) == ["g-default-sg", "g-other", g["id"]]


def test_missing_network_or_subnets_is_drift_not_creation(monkeypatch, tmp_path):
    for empty in ("networks", "subnets"):
        mod, cloud = load_infra(monkeypatch, tmp_path)
        cloud[empty].clear()
        assert cli(mod, "status") == 3, f"без {empty} — расхождение"
        assert cli(mod, "apply") == 3, f"без {empty} apply не создаёт"
        assert not changing(cloud), "ни одного изменяющего вызова"
        assert not cloud[empty] and not [g for g in cloud["groups"].values() if g["name"] == "task-vm"]


def test_two_networks_is_error_not_choice(monkeypatch, tmp_path, capsys):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cloud["networks"]["n-x"] = {"id": "n-x", "name": "sandbox-net"}
    for cmd in ("status", "apply"):
        with pytest.raises(SystemExit) as e:
            cli(mod, cmd)
        assert e.value.code == 2
    text = shown(capsys)
    assert "сетей в каталоге 2 (default, sandbox-net)" in text       # имена — можно, ID — нет
    assert_safe(text, tmp_path, cloud)
    assert not changing(cloud) and not [g for g in cloud["groups"].values() if g["name"] == "task-vm"]


def test_group_in_foreign_network_is_not_duplicated(monkeypatch, tmp_path, capsys):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cloud["groups"]["g-stale"] = {"id": "g-stale", "name": "task-vm", "network_id": "n-gone", "rules": []}
    assert cli(mod, "status") == 3
    with pytest.raises(SystemExit) as e:
        cli(mod, "apply")
    assert e.value.code == 2
    text = shown(capsys)
    assert "группа task-vm в другой сети" in text
    assert_safe(text, tmp_path, cloud, "n-gone")                  # ID самой группы и её сети — не в выводе
    assert not changing(cloud), "вторую task-vm не создаём, чужую не трогаем"
    assert len([g for g in cloud["groups"].values() if g["name"] == "task-vm"]) == 1


def test_cli_error_is_not_swallowed_and_home_removed(monkeypatch, tmp_path, capsys):
    mod, cloud = load_infra(monkeypatch, tmp_path)
    cloud["fail"] = f"ERROR: rpc error: code = PermissionDenied desc = Permission denied: folder {FOLDER}, cloud {CLOUD}, " \
                     f"key {tmp_path / 'sa.json'}, addr {CTL}"                  # сырой stderr yc — в вывод не попадает
    for cmd in ("apply", "status"):
        with pytest.raises(SystemExit) as e:
            cli(mod, cmd)
        assert e.value.code == 2
        assert not cloud["home"].exists(), "временный HOME удалён и по ошибке CLI"
    text = shown(capsys)
    assert text.count("ОШИБКА: yc config set: код 1, PermissionDenied") == 2      # fake падает с первого вызова — config set
    assert_safe(text, tmp_path, cloud)
    assert cli(mod, "bogus") == 2


def test_cli_stderr_is_not_passed_through(monkeypatch, tmp_path, capsys):
    """Настоящий `run` (форматирование ошибки) на фиктивном процессе — `spawn`: сырой stderr `yc` с ID, адресом и путём ключа
    в вывод не попадает, остаётся команда, код выхода и код gRPC. stderr без кода gRPC — тоже без сырого текста."""
    mod, cloud = load_infra(monkeypatch, tmp_path, fake_run=False)
    raw = [f"ERROR: rpc error: code = PermissionDenied desc = Permission denied: folder {FOLDER}, cloud {CLOUD}, "
           f"key {tmp_path / 'sa.json'}, addr {CTL}, network n-default"]
    homes = []

    def spawn(cmd, env):
        homes.append(env["HOME"])
        return (0, "", "") if cmd[1:3] == ["config", "set"] else (1, "", raw[0])
    monkeypatch.setattr(mod, "spawn", spawn)
    for cmd in ("apply", "status"):
        with pytest.raises(SystemExit) as e:
            cli(mod, cmd)
        assert e.value.code == 2
        assert shown(capsys) == "ОШИБКА: yc vpc network list: код 1, PermissionDenied\n", "команда, код выхода, код gRPC — и ничего сырого"
    assert homes and all(Path(h).name.startswith("yc-neral-sanbox-") for h in homes), "процессу — временный HOME"
    assert not any(Path(h).exists() for h in homes), "временные HOME процесса удалены"
    raw[0] = "ERROR: for rule spec port or [from/to]-port fields is required"      # ошибка формы запроса CLI — без code gRPC
    with pytest.raises(SystemExit) as e:
        cli(mod, "status")
    assert e.value.code == 2 and shown(capsys) == "ОШИБКА: yc vpc network list: код 1\n"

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
    временный HOME, конфиг «владельца» не создан и не изменён, а временный HOME удалён по выходе из сессии."""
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
    with real_mod.yc_session(real_mod.check_inv(real_mod.load_inventory(inv))) as home:
        written = home / ".config" / "yandex-cloud" / "config.yaml"
        assert written.is_file(), "конфиг должен уйти во временный HOME"
        assert "owner-folder" not in written.read_text() and "folder-id: f1" in written.read_text(), "записан наш профиль, не владельца"
        assert home.name.startswith("yc-neral-sanbox-")
    assert not home.exists(), "временный HOME удалён по выходе из yc_session"
    assert owner_cfg.read_bytes() == before, "конфиг «владельца» изменён — изоляции нет"
    assert not list((owner / ".config" / "yandex-cloud").glob("logs/*yc_config*")), "yc писал лог в HOME владельца"
