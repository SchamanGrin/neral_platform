"""Сетевой контур Sandbox в каталоге `neral-sanbox` Яндекс Облака: группа `task-vm` в сети каталога.

Сеть и подсети не создаются и не выбираются по имени (ADR-038): используется единственная сеть каталога —
авто-созданная `default` с её подсетями (`ru-central1-a`, `d`, `e`, `f`). Изоляцию даёт сама облачная сеть
(маршрутов к другим сетям нет) и группа `task-vm` без правила Self, а не имя сети. Если сетей в каталоге не одна —
остановка (код 2), не выбираем молча. `apply` создаёт только группу `task-vm` и её правила.

Только stdlib. Клиент — `yc` CLI (`--format json`) с изолированным `HOME` во временном каталоге: `yc` 1.29.0 не знает
ни `YC_CONFIG_PATH`, ни изолирующего `--profile` (оба пишут в конфиг активного профиля владельца), а с чужим `HOME`
кладёт конфиг в `<HOME>/.config/yandex-cloud/`. Профиль создаётся из ключа SA (`yc config set service-account-key`);
конфиг владельца `~/.config/yandex-cloud/config.yaml` не читается и не меняется, временный каталог удаляется по
завершении команды. Весь CLI — через одну точку `run`. Данные окружения — `inventory.env` этого каталога
(`NERAL_SANBOX_INVENTORY`, по умолчанию рядом со скриптом); ключ и ID облака в вывод не печатаются, в документах
и отчётах — только имена.

Правила `task-vm` (ADR-036, `lab/docs/sandbox.md`, «Сети»): ingress tcp 22 и tcp 443 только с адреса `lab-ctl`
(`LAB_CTL_ADDR/32`), egress — любой на 0.0.0.0/0; без правила Self, без ссылок на группы, без ICMP.

Команды (`python3 -I infra.py <команда>`):
  apply      сеть каталога и её подсети — найти и показать (только чтение); группа `task-vm` — найти или создать;
             правила сверить с ожидаемыми: недостающие добавить, лишние снять (одно изменение — один вызов CLI).
             Ошибка CLI — ненулевой код, «тихого» продолжения нет. Повтор на неизменённом облаке — только чтение.
             Сети или подсетей в каталоге нет — код 3, ничего не создаётся: сеть и подсети — владельцу.
  status     то же чтение и сверка, без изменений: 0 — полное совпадение, 3 — расхождение (что лишнее, чего не
             хватает), 2 — ошибка данных окружения / CLI / в каталоге не одна сеть
"""

import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

SG = "task-vm"
HERE = Path(__file__).resolve().parent


def die(msg: str, code: int = 2) -> None:
    print(f"ОШИБКА: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# --- точка подмены в fake-тесте: единственный запуск `yc` (и единственное место, где выбирается каталог конфига)
def run(cmd: list[str], home: Path) -> str:
    """Запуск `yc` с `HOME=<временный каталог>`: конфиг CLI — `<home>/.config/yandex-cloud/config.yaml`, конфиг владельца не трогается.
    Не нулевой код — исключение с текстом ошибки (без «тихого» продолжения)."""
    env = dict(os.environ, HOME=str(home), YC_CONFIG_PATH=str(home / "config.yaml"))   # YC_CONFIG_PATH — про запас: старшие версии CLI его уважают
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if p.returncode != 0:
        raise RuntimeError(f"yc: код {p.returncode}: {(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout


def load_inventory(path: Path) -> dict:
    """KEY=VALUE без кавычек; без `source` — значение может быть не shell-совместимым."""
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def check_inv(inv: dict) -> dict:
    """Отказ до первого обращения к API: адрес lab-ctl, ключ SA (файл 600), каталог, облако."""
    addr = (inv.get("LAB_CTL_ADDR") or "").strip()
    try:
        ipaddress.IPv4Address(addr)
    except ValueError:
        die("LAB_CTL_ADDR не задан или не IPv4 (inventory.env neral-sanbox): адрес lab-ctl — источник правил task-vm")
    for k in ("YC_SA_KEY_FILE", "YC_FOLDER_ID", "YC_CLOUD_ID"):
        if not (inv.get(k) or "").strip():
            die(f"{k} не задан (inventory.env neral-sanbox)")
    key = Path(inv["YC_SA_KEY_FILE"])
    if not key.is_file():
        die("YC_SA_KEY_FILE: файла нет")
    mode = key.stat().st_mode & 0o777
    if mode != 0o600:
        die(f"YC_SA_KEY_FILE: права {oct(mode)}, нужен 600")
    return {"addr": addr, "key": str(key), "folder": inv["YC_FOLDER_ID"], "cloud": inv["YC_CLOUD_ID"]}


# --- правила: ожидаемые — те же ключи, что rule_key фактических
def rule_key(r: dict) -> tuple:
    """Фактическое правило (форма ответа CLI, snake_case: direction INGRESS/EGRESS, ports.from_port/to_port — строки,
    protocol_name TCP/ANY, cidr_blocks.v4_cidr_blocks/v6_cidr_blocks, predefined_target) → нормализованный кортеж
    (направление, протокол, порты, v4, v6, группы, predefined) в нижнем регистре; без id/description."""
    p = r.get("ports") or {}
    c = r.get("cidr_blocks") or {}

    def low(x):
        return x.lower() if isinstance(x, str) else x

    def port(x):
        return int(x) if x is not None else None

    return (low(r.get("direction")), low(r.get("protocol_name") or r.get("protocol")),
            port(p.get("from_port")), port(p.get("to_port")),
            tuple(sorted(c.get("v4_cidr_blocks") or [])), tuple(sorted(c.get("v6_cidr_blocks") or [])),
            tuple(sorted(r.get("security_group_id") and [r["security_group_id"]] or (r.get("target") or {}).get("security_group_ids") or [])),
            r.get("predefined_target"))


def wanted_rules(addr: str) -> list[tuple]:
    return [
        ("ingress", "tcp", 22, 22, (f"{addr}/32",), (), (), None),
        ("ingress", "tcp", 443, 443, (f"{addr}/32",), (), (), None),
        ("egress", "any", None, None, ("0.0.0.0/0",), (), (), None),
    ]


def rule_str(k: tuple) -> str:
    direction, proto, pmin, pmax, v4, v6, sg, pre = k
    ports = "" if pmin is None else str(pmin) if pmin == pmax else f" {pmin}-{pmax}"
    c = ",".join(v4 + v6) or "-"
    s = f"{direction} {proto}{ports} {'к' if direction == 'egress' else 'от'} {c}"
    if sg:
        s += f" (группы: {','.join(sg)})"
    if pre:
        s += f" (predefined={pre})"
    return s


def plan_rules(actual: list[dict], wanted: list[tuple]) -> tuple[list[str], list[tuple]]:
    """(id лишних фактических, недостающие ожидаемые). Дубликат ожидаемого — лишний."""
    seen: set[tuple] = set()
    to_delete: list[str] = []
    for r in actual:
        k = rule_key(r)
        if k in wanted and k not in seen:
            seen.add(k)
        else:
            to_delete.append(r["id"])
    return to_delete, [w for w in wanted if w not in seen]


def add_rule_args(rule: tuple) -> list[str]:
    """Спека `--add-rule` в форме CLI 1.29.0: без портов (ANY) — обязательно `port=any`, иначе CLI отвергает
    «for rule spec port or [from/to]-port fields is required» (справка CLI говорит, что `port` только для tcp/udp —
    расхождение подтверждено на реальном облаке, блок 2)."""
    direction, proto, pmin, pmax, v4, _v6, _sg, _pre = rule
    s = f"direction={direction},protocol={proto}"
    s += f",from-port={pmin},to-port={pmax}" if pmin is not None else ",port=any"
    s += ",v4-cidrs=" + ",".join(v4)
    return ["--add-rule", s]


# --- клиент yc
def yc(runner, home: Path, *args: str):
    """`yc <args> --format json` → JSON (пустой вывод — None)."""
    out = runner(["yc", *args, "--format", "json"], home).strip()
    return json.loads(out) if out else None


def yc_home() -> Path:
    """Временный `HOME` для `yc`: конфиг — `<home>/.config/yandex-cloud/config.yaml`, а не `~/.config/yandex-cloud/` владельца."""
    return Path(tempfile.mkdtemp(prefix="yc-neral-sanbox-"))


def yc_profile(runner, home: Path, cfg: dict) -> None:
    """Профиль из ключа SA в изолированном `HOME` — конфиг владельца не трогается."""
    yc(runner, home, "config", "set", "service-account-key", cfg["key"])
    yc(runner, home, "config", "set", "folder-id", cfg["folder"])
    yc(runner, home, "config", "set", "cloud-id", cfg["cloud"])


@contextmanager
def yc_session(cfg: dict):
    """Изолированный `HOME` с профилем SA на время команды. Удаляется в finally — профиль с путём к ключу SA
    не остаётся в /tmp ни при нормальном завершении, ни по ошибке CLI."""
    home = yc_home()
    try:
        yc_profile(run, home, cfg)
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


# --- объекты каталога
def find_network(runner, home: Path, folder: str) -> dict | None:
    """Единственная сеть каталога — авто-созданная `default` (ADR-038). Не одна — остановка: не выбираем молча."""
    nets = yc(runner, home, "vpc", "network", "list", "--folder-id", folder) or []
    if len(nets) > 1:
        die(f"сетей в каталоге {len(nets)} ({', '.join(sorted(str(n.get('name')) for n in nets))}) — ожидалась одна, "
            "сверьтесь с владельцем, не выбираю")
    return nets[0] if nets else None


def find_subnets(runner, home: Path, folder: str) -> list[dict]:
    return yc(runner, home, "vpc", "subnet", "list", "--folder-id", folder) or []


def net_subnets(subs: list[dict], net_id: str | None) -> list[dict]:
    """Подсети сети каталога по зонам — только показываем: не создаём и не меняем."""
    return sorted((s for s in subs if net_id and s.get("network_id") == net_id), key=lambda s: s.get("zone_id") or "")


def subnet_line(s: dict) -> str:
    return f"{s.get('zone_id')} {'/'.join(s.get('v4_cidr_blocks') or [])}"


def find_group(runner, home: Path, folder: str) -> dict | None:
    groups = yc(runner, home, "vpc", "security-group", "list", "--folder-id", folder) or []
    found = [g for g in groups if g.get("name") == SG]
    if len(found) > 1:
        die(f"групп с именем {SG} несколько ({len(found)}) — сверьтесь с владельцем, не выбираю")
    return found[0] if found else None


def audit(runner, home: Path, folder: str, addr: str) -> dict:
    """Чтение каталога: что есть, чего не хватает, что лишнее — без изменений."""
    net = find_network(runner, home, folder)
    net_id = net["id"] if net else None
    subs = net_subnets(find_subnets(runner, home, folder), net_id)
    group = find_group(runner, home, folder)
    rules = []
    if group:
        g = yc(runner, home, "vpc", "security-group", "get", "--id", group["id"]) or {}
        rules = g.get("rules") or []
    problems: list[str] = []
    if not net:
        problems.append("сети в каталоге нет — сверьтесь с владельцем: infra.py сеть не создаёт")
    elif not subs:
        problems.append(f"в сети {net['name']} нет подсетей — сверьтесь с владельцем: infra.py подсети не создаёт")
    if not group:
        problems.append(f"группы {SG} нет")
    elif group.get("network_id") != net_id:
        problems.append(f"группа {SG} в другой сети (не {net['name'] if net else 'сеть каталога'}) — сверьтесь с владельцем")
    else:
        to_delete, to_add = plan_rules(rules, wanted_rules(addr))
        problems += [f"правило лишнее: {rule_str(rule_key(r))}" for r in rules if r["id"] in to_delete]
        problems += [f"правила не хватает: {rule_str(w)}" for w in to_add]
    return {"net": net, "subnets": subs, "group": group, "rules": rules, "problems": problems}


def print_state(a: dict) -> None:
    net = a["net"]
    print(f"сеть каталога: {net['name'] if net else 'нет'}")
    for s in a["subnets"]:
        print(f"  подсеть {s.get('name')}: {subnet_line(s)}")
    if net and not a["subnets"]:
        print("  подсетей нет")
    print(f"группа {SG}: {'есть' if a['group'] else 'нет'}")
    for r in a["rules"]:
        print(f"  правило: {rule_str(rule_key(r))}")


def cmd_apply(inv: dict) -> int:
    cfg = check_inv(inv)
    with yc_session(cfg) as home:
        a = audit(run, home, cfg["folder"], cfg["addr"])
        print_state(a)
        if not a["net"] or not a["subnets"]:
            for p in a["problems"]:
                print(f"НЕ СОШЛОСЬ: {p}", file=sys.stderr)
            return 3                                     # сеть и подсети — владельцу: apply создаёт только группу
        if a["group"] and a["group"].get("network_id") != a["net"]["id"]:
            die(f"группа {SG} в другой сети — вторую не создаю, сверьтесь с владельцем")
        if a["group"]:
            gid = a["group"]["id"]
            print(f"группа {SG}: есть")
        else:
            g = yc(run, home, "vpc", "security-group", "create", SG, "--folder-id", cfg["folder"], "--network-id", a["net"]["id"],
                   "--description", "Sandbox BI Lab: ВМ заданий — 22/443 только с lab-ctl, egress в интернет")
            gid = g["id"]
            print(f"группа {SG}: создана")
        rules = (yc(run, home, "vpc", "security-group", "get", "--id", gid) or {}).get("rules") or []
        to_delete, to_add = plan_rules(rules, wanted_rules(cfg["addr"]))
        for r in rules:
            if r["id"] in to_delete:
                yc(run, home, "vpc", "security-group", "update-rules", "--id", gid, "--delete-rule-id", r["id"])
                print(f"группа {SG}: снято лишнее правило {rule_str(rule_key(r))}")
        for w in to_add:
            yc(run, home, "vpc", "security-group", "update-rules", "--id", gid, *add_rule_args(w))
            print(f"группа {SG}: добавлено правило {rule_str(w)}")
        left = audit(run, home, cfg["folder"], cfg["addr"])["problems"]
        if left:
            for p in left:
                print(f"НЕ СОШЛОСЬ: {p}", file=sys.stderr)
            return 3
        print("apply: контур в нужном состоянии")
        return 0


def cmd_status(inv: dict) -> int:
    cfg = check_inv(inv)
    with yc_session(cfg) as home:
        a = audit(run, home, cfg["folder"], cfg["addr"])
        print_state(a)
        if a["problems"]:
            print("status: РАСХОЖДЕНИЕ")
            for p in a["problems"]:
                print(f"  - {p}")
            return 3
        print("status: совпадает")
        return 0


def main(argv: list[str]) -> int:
    inv_path = Path(os.environ.get("NERAL_SANBOX_INVENTORY") or HERE / "inventory.env")
    if not inv_path.is_file():
        die(f"нет inventory.env ({inv_path}) — см. inventory.env.example")
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "apply":
        try:
            return cmd_apply(load_inventory(inv_path))
        except RuntimeError as e:
            die(str(e))
    if cmd == "status":
        try:
            return cmd_status(load_inventory(inv_path))
        except RuntimeError as e:
            die(str(e))
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
