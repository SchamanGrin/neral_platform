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
(`NERAL_SANBOX_INVENTORY`, по умолчанию рядом со скриптом). Вывод безопасен для логов и CI: печатаются только имена
объектов, зоны и правила (направление, протокол, порты, роль цели); адрес `lab-ctl`, CIDR подсетей, ID ресурсов, каталога
и облака, пути ключа и inventory в вывод не попадают. Ошибка CLI — команда, код выхода и код gRPC, без сырого stderr
(в нём бывают все эти данные). В документах и отчётах — только имена.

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
import re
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
    Не нулевой код — исключение `yc_error` (без «тихого» продолжения, без сырого stderr в выводе)."""
    env = dict(os.environ, HOME=str(home), YC_CONFIG_PATH=str(home / "config.yaml"))   # YC_CONFIG_PATH — про запас: старшие версии CLI его уважают
    code, out, err = spawn(cmd, env)
    if code != 0:
        raise yc_error(cmd, code, err, out)
    return out


def spawn(cmd: list[str], env: dict) -> tuple[int, str, str]:
    """Процесс `yc` → (код выхода, stdout, stderr). Отдельно от `run`, чтобы тест мог подставить ответ процесса и проверить
    настоящий `run` — в том числе что сырой stderr не уходит в вывод."""
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


GRPC_CODES = frozenset(("Cancelled", "Unknown", "InvalidArgument", "DeadlineExceeded", "NotFound", "AlreadyExists", "PermissionDenied",
                        "ResourceExhausted", "FailedPrecondition", "Aborted", "OutOfRange", "Unimplemented", "Internal", "Unavailable",
                        "DataLoss", "Unauthenticated"))
YC_WORDS = frozenset(("config", "set", "vpc", "network", "subnet", "security-group", "list", "create", "get", "update-rules"))


def yc_error(cmd: list[str], code: int, err: str, out: str) -> RuntimeError:
    """Ошибка CLI для вывода. Сырой stderr не передаётся: в нём бывают ID ресурсов, путь ключа, адреса. Только команда `yc`
    (первые слова из словаря её подкоманд — значения аргументов не печатаются), код выхода и код gRPC (`code = …` в тексте
    `yc`, из известного набора)."""
    op = []
    for w in cmd[1:]:
        if w not in YC_WORDS:
            break
        op.append(w)
    m = re.search(r"\bcode = (\w+)", err) or re.search(r"\bcode = (\w+)", out)
    grpc = m.group(1) if m and m.group(1) in GRPC_CODES else None
    return RuntimeError(f"{' '.join(['yc', *op])}: код {code}" + (f", {grpc}" if grpc else ""))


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


ANY_V4 = "0.0.0.0/0"


def rule_str(k: tuple, a: dict) -> str:
    """Правило для вывода: направление, протокол, порты и роль цели. Адрес lab-ctl, CIDR подсетей каталога и ID групп не печатаются.
    Роли — по данным сверки `a` (`addr` — адрес lab-ctl, `subnets` — подсети каталога, `group` — наша группа)."""
    direction, proto, pmin, pmax, v4, v6, sg, pre = k
    ports = "" if pmin is None else str(pmin) if pmin == pmax else f"{pmin}-{pmax}"
    zones = {c: s.get("zone_id") for s in a["subnets"] for c in (s.get("v4_cidr_blocks") or [])}
    own = (a.get("group") or {}).get("id")
    roles = []
    for c in v4:
        role = "lab-ctl" if a["addr"] and c == f"{a['addr']}/32" else "любой адрес" if c == ANY_V4 \
            else f"подсеть каталога {zones[c]}" if c in zones else "другой CIDR"
        if role not in roles:
            roles.append(role)
    if v6:
        roles.append("IPv6")
    if sg:
        roles.append("Self" if list(sg) == [own] else "другая группа безопасности")
    if pre:
        roles.append(f"predefined={pre}")
    return f"{direction} {proto}{ports} → {', '.join(roles) or '-'}"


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
    a = {"net": net, "subnets": subs, "group": group, "rules": rules, "addr": addr, "problems": []}
    problems = a["problems"]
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
        problems += [f"правило лишнее: {rule_str(rule_key(r), a)}" for r in rules if r["id"] in to_delete]
        problems += [f"правила не хватает: {rule_str(w, a)}" for w in to_add]
    return a


def print_state(a: dict) -> None:
    net = a["net"]
    print(f"сеть каталога: {net['name'] if net else 'нет'}")
    for s in a["subnets"]:
        print(f"  подсеть {s.get('name')}: {s.get('zone_id')}")          # CIDR подсетей — данные окружения, не печатаем
    if net and not a["subnets"]:
        print("  подсетей нет")
    print(f"группа {SG}: {'есть' if a['group'] else 'нет'}")
    for r in a["rules"]:
        print(f"  правило: {rule_str(rule_key(r), a)}")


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
            print(f"группа {SG}: есть")
        else:
            a["group"] = yc(run, home, "vpc", "security-group", "create", SG, "--folder-id", cfg["folder"], "--network-id", a["net"]["id"],
                             "--description", "Sandbox BI Lab: ВМ заданий — 22/443 только с lab-ctl, egress в интернет")
            print(f"группа {SG}: создана")
        gid = a["group"]["id"]
        rules = (yc(run, home, "vpc", "security-group", "get", "--id", gid) or {}).get("rules") or []
        to_delete, to_add = plan_rules(rules, wanted_rules(cfg["addr"]))
        for r in rules:
            if r["id"] in to_delete:
                yc(run, home, "vpc", "security-group", "update-rules", "--id", gid, "--delete-rule-id", r["id"])
                print(f"группа {SG}: снято лишнее правило {rule_str(rule_key(r), a)}")
        for w in to_add:
            yc(run, home, "vpc", "security-group", "update-rules", "--id", gid, *add_rule_args(w))
            print(f"группа {SG}: добавлено правило {rule_str(w, a)}")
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
        die("нет inventory.env (NERAL_SANBOX_INVENTORY или рядом с infra.py) — см. inventory.env.example")   # путь не печатаем
    fn = {"apply": cmd_apply, "status": cmd_status}.get(argv[1] if len(argv) > 1 else "")
    if not fn:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        inv = load_inventory(inv_path)
    except OSError as e:                    # путь к inventory в сообщении не печатаем
        die(f"inventory.env не читается ({type(e).__name__}) — проверьте файл и права")
    try:
        return fn(inv)
    except RuntimeError as e:               # ошибка CLI — текст уже без сырого stderr
        die(str(e))
    except OSError as e:                    # yc не найден или не запускается, ключ SA недоступен — без пути из сообщения
        die(f"ошибка окружения ({type(e).__name__}): yc не запускается или ключ SA недоступен")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
