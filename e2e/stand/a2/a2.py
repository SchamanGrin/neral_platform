"""Облако A2 для стенда прогонов (`stand.sh`): тестовый проект — сеть, группа, ВМ прогона, уборка.

Только stdlib (R14). Данные окружения — `inventory.env` тестового проекта (`A2_TEST_INVENTORY`, по умолчанию
`$DEVOPS_REPO/servers/a2-test/inventory.env`). Ключ API читается программно и не выводится; id и адреса облака
стенд держит в каталоге состояния прогона (вне итогов), в вывод и итоги идут имена ВМ.

Команды (`python3 -I a2.py <команда>`):
  key                              проверить, что ключ API есть (без обращения к облаку)
  infra                            сеть `e2e-net` и группа `e2e-ssh` — найти или создать (R1)
  create <state> <name> <ttl_min> <flavor> <idle_min>   заказать ВМ, сразу дать имя, срок, простой и пульс (R2, R7)
  exists <name>                    код 0, если в проекте есть ВМ с таким именем (уникальность имени ВМ `run`)
  find <state> <task> session|run [<name>]   найти ВМ задачи по имени: id, имя — в <state>; код 4 — нет, 5 — их
                                   несколько (имена — в вывод)
  wait <state> <timeout_s>         ждать active/on и публичный адрес; адрес — в <state>/ip
  start <state> <timeout_s>        включить выключенную ВМ (таймер простоя) и ждать, как `wait`
  age <state>                      секунд от created_at ВМ прогона
  life <state>                     `<возраст, с> <ttl, мин> <idle, мин>` из created_at и комментария
  beat <state> [lost]              пульс: `beat=<сейчас>` в комментарии (R7, R9); `lost` — связь потеряна (R20)
  delete <state>                   снять внешний адрес, удалить ВМ с дисками, дождаться исчезновения (R5)
  reap                             удалить ВМ проекта: e2e-… старше срока или без пульса дольше простоя (кроме lost=1),
                                   безымянные старше 10 мин; прочие ВМ не трогает (R8)
  status                           ВМ проекта: имя, состояние, возраст, остаток простоя и срока; число публичных адресов
  ctl-infra                        группа `lab-ctl` управляющей ВМ: найти или создать, правила — ssh только с адреса
                                   владельца и tcp 8443–8452 от всех (адрес — LAB_CTL_SSH_FROM); группу e2e-ssh не трогает
  ctl-create <state>               заказать управляющую ВМ `lab-ctl` ( тариф LAB_CTL_FLAVOR, без срока — уборщик её не трогает)
  ctl-wait <state> <timeout_s>     ждать active/on и публичный адрес; адрес — в <state>/ip
  ctl-delete <state>               удалить lab-ctl (с адресом и дисками) — только по решению владельца
  gitea-infra                      группа `gitea`: найти или создать, правила — ssh только с адреса владельца /32,
                                   tcp 443 от всех (адрес — GITEA_SSH_FROM); группы e2e-ssh и lab-ctl не трогает
  gitea-create <state>             заказать постоянную ВМ `gitea` (тариф m1.2small, без срока — уборщик не трогает)
  gitea-wait <state> <timeout_s>   ждать active/on и публичный адрес; адрес — в <state>/ip
  gitea-delete <state>             удалить ВМ `gitea` — только по точному id из state и подтверждённой принадлежности
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("A2_API_URL", "https://my-api.a2-cloud.ru/api/v1")
NET, NET_CIDR, GROUP = "e2e-net", "10.77.0.0/24", "e2e-ssh"
IMAGE = "Ubuntu 24.04"
VM_USER = "e2e"
SSH_KEY_NAME = "neral-e2e-test-vm"       # имя ключа тестовых ВМ в кабинете (вносит владелец)
DISK_GB = 40
# управляющая ВМ lab-ctl (паспорт devops/servers/lab-ctl): имя без префикса e2e- — уборщик её не трогает
CTL_NAME, CTL_GROUP = "lab-ctl", "lab-ctl"
CTL_DISK_GB = 40
CTL_PORTS = (8443, 8452)                 # вход кандидатов: https-прокси и порт на задание (Caddy — в C1)
CTL_SSH_KEY_NAME = "neral-e2e-test-vm"    # имя ключа lab-ctl в кабинете (вносит владелец; переопределяется LAB_CTL_SSH_KEY)
# постоянная ВМ Gitea (паспорт devops/servers/gitea): имя без префикса e2e-, своя группа, публично только 443
GITEA_VM_NAME, GITEA_GROUP, GITEA_VM_COMMENT = "gitea", "gitea", "neral-gitea: постоянная ВМ Gitea, без срока"
GITEA_GROUP_DESC = "neral-gitea: ssh только с адреса владельца, https 443 от всех"   # маркер принадлежности группы
GITEA_CREATE_INTENT = "gitea-create.intent"                                        # <state>/…: create начат, результат не подтверждён
GITEA_VM_FLAVOR, GITEA_VM_DISK_GB, GITEA_HTTPS_PORT = "m1.2small", 40, 443
DEFAULT_TTL_MIN = 180                    # ВМ `e2e-…` без срока в комментарии
ORPHAN_S = 600                           # безымянная ВМ старше — сирота с потерянным ответом создания


class StandError(Exception):
    """Ошибка стенда: код выхода 2 (3 — удаление)."""


def die(msg: str, code: int = 2):
    print(f"a2: {msg}", file=sys.stderr)
    sys.exit(code)


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE построчно, без интерпретации shell (в значениях бывает `|`)."""
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def inventory() -> dict[str, str]:
    p = os.environ.get("A2_TEST_INVENTORY")
    if not p:
        devops = os.environ.get("DEVOPS_REPO")
        if not devops:
            die("не задано DEVOPS_REPO (или A2_TEST_INVENTORY): нужен inventory.env тестового проекта A2")
        p = str(Path(devops) / "servers" / "a2-test" / "inventory.env")
    path = Path(p)
    if not path.exists():
        die(f"нет {path}: данные окружения тестового проекта A2 (шаблон — inventory.env.example)")
    inv = read_env_file(path)
    for k in ("KEYS_DIR", "A2_API_ENV_FILE", "A2_API_KEY_VAR", "A2_PROJECT_ID", "VM_KEY_FILE"):
        if not inv.get(k):
            die(f"в {path} не задано {k}")
    return inv


def api_key(inv: dict) -> str:
    f = Path(inv["KEYS_DIR"]) / inv["A2_API_ENV_FILE"]
    var = inv["A2_API_KEY_VAR"]
    if not f.exists():
        die(f"нет файла ключей {inv['A2_API_ENV_FILE']} в KEYS_DIR")
    key = read_env_file(f).get(var, "")
    if not key:
        die(f"ключ API недоступен: в {inv['A2_API_ENV_FILE']} нет переменной {var}")
    return key


class A2:
    def __init__(self):
        self.inv = inventory()
        self.key = api_key(self.inv)
        self.project = int(self.inv["A2_PROJECT_ID"])

    def call(self, method: str, path: str, body: dict | None = None, ok=(200, 201, 202, 204)):
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(6):
            req = urllib.request.Request(API + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self.key}", "Accept": "application/json",
                "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    raw = r.read()
                    code = r.status
            except urllib.error.HTTPError as e:
                raw, code = e.read(), e.code
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt == 5:
                    raise StandError(f"A2 API {method} {self.redact(path)}: нет связи ({type(e).__name__})")
                time.sleep(5)
                continue
            if code == 429 or code >= 500:
                if attempt == 5:
                    raise StandError(f"A2 API {method} {self.redact(path)}: {code}")
                time.sleep(5 * (attempt + 1))
                continue
            if code not in ok:
                msg = ""
                try:
                    msg = str(json.loads(raw).get("message", ""))[:200]
                except Exception:
                    pass
                raise StandError(f"A2 API {method} {self.redact(path)}: {code} {msg}".rstrip())
            if not raw:
                return None
            body_ = json.loads(raw)
            return body_.get("data", body_) if isinstance(body_, dict) else body_
        raise StandError(f"A2 API {method} {self.redact(path)}: исчерпаны попытки")

    @staticmethod
    def redact(path: str) -> str:
        """В сообщениях — путь без id ресурсов (A7)."""
        return re.sub(r"/\d+", "/…", path.split("?")[0])

    def status_code(self, path: str) -> int:
        try:
            self.call("GET", path)
            return 200
        except StandError as e:
            m = re.search(r": (\d{3})", str(e))
            if m:
                return int(m.group(1))
            raise

    # --- ресурсы проекта
    def servers(self) -> list[dict]:
        return [s for s in self.call("GET", "/servers") if int(s.get("project_id") or 0) == self.project]

    def server(self, sid) -> dict | None:
        try:
            return self.call("GET", f"/servers/{sid}")
        except StandError as e:
            if re.search(r": 40[34]\b", str(e)):
                return None
            raise

    def networks(self) -> list[dict]:
        return [n for n in self.call("GET", f"/networks?project_id={self.project}")
                if int(n.get("project_id") or self.project) == self.project]

    def groups(self) -> list[dict]:
        return [g for g in self.call("GET", f"/security-groups?project_id={self.project}")
                if int(g.get("project_id") or 0) == self.project]

    def floating_used(self) -> int:
        return int(self.call("GET", "/tenant/quota")["network"]["floating_ips"]["used"])


# --- время
def parse_ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def age_s(srv: dict) -> float:
    return time.time() - parse_ts(srv["created_at"])


def ttl_of(srv: dict) -> int:
    m = re.search(r"ttl=(\d+)m", str(srv.get("comment") or ""))
    return int(m.group(1)) if m else DEFAULT_TTL_MIN


def life_of(srv: dict) -> dict:
    """Комментарий ВМ `e2e-stand ttl=<мин>m idle=<мин>m beat=<unix> [lost=1]`; старый вид — только `ttl` (R7)."""
    c = str(srv.get("comment") or "")
    idle = re.search(r"\bidle=(\d+)m", c)
    beat = re.search(r"\bbeat=(\d+)", c)
    return {"ttl": ttl_of(srv), "idle": int(idle.group(1)) if idle else None,
            "beat": int(beat.group(1)) if beat else None, "lost": bool(re.search(r"\blost=1\b", c))}


def comment(ttl: int, idle: int | None, beat: int | None, lost: bool = False) -> str:
    parts = ["e2e-stand", f"ttl={ttl}m"]
    if idle is not None:
        parts += [f"idle={idle}m", f"beat={beat or int(time.time())}"]
    if lost:
        parts.append("lost=1")
    return " ".join(parts)


# --- команды
def cmd_key():
    api_key(inventory())


def cmd_infra(a: A2):
    nets = [n for n in a.networks() if n.get("name") == NET]
    if nets:
        print(f"сеть {NET}: есть")
    else:
        routers = a.call("GET", "/routers")
        router = next((r for r in routers if r.get("is_default")), routers[0] if routers else None)
        if not router:
            raise StandError("у тенанта нет роутера — сеть без выхода; роутер создаёт владелец в кабинете")
        a.call("POST", "/networks", {"project_id": a.project, "name": NET, "cidr": NET_CIDR,
                                     "router_id": router["id"]})
        print(f"сеть {NET}: создана ({NET_CIDR}, роутер тенанта)")
    groups = [g for g in a.groups() if g.get("name") == GROUP]
    if groups:
        g = groups[0]
        print(f"группа {GROUP}: есть")
    else:
        g = a.call("POST", "/security-groups", {"project_id": a.project, "name": GROUP,
                                                "description": "e2e-stand: вход только ssh"})
        print(f"группа {GROUP}: создана")
    g = a.call("GET", f"/security-groups/{g['id']}")
    ingress = [r for r in g.get("rules", []) if r.get("direction") == "ingress"]
    if not any(r.get("protocol") == "tcp" and str(r.get("port_range_min")) == "22" for r in ingress):
        a.call("POST", f"/security-groups/{g['id']}/rules", {"direction": "ingress", "protocol": "tcp",
                                                            "port_min": 22, "port_max": 22,
                                                            "remote_ip": "0.0.0.0/0", "ethertype": "IPv4"})
        print(f"группа {GROUP}: правило ingress tcp 22")
    extra = [r for r in ingress if not (r.get("protocol") == "tcp" and str(r.get("port_range_min")) == "22"
                                        and str(r.get("port_range_max")) == "22")]
    for r in extra:
        a.call("DELETE", f"/security-groups/{g['id']}/rules/{r['id']}")
        print(f"группа {GROUP}: снято лишнее входящее правило")


def find_infra(a: A2) -> tuple[dict, dict]:
    nets = [n for n in a.networks() if n.get("name") == NET]
    groups = [g for g in a.groups() if g.get("name") == GROUP]
    if not nets or not groups:
        raise StandError(f"нет {NET} или {GROUP} в тестовом проекте — `stand.sh infra`")
    return nets[0], groups[0]


def find_tariff(a: A2, flavor: str) -> str:
    for svc in a.call("GET", "/tariffs")["services"]:
        if svc.get("slug") != "openstack-vm":
            continue
        for t in svc.get("tariffs", []):
            if t.get("name") == flavor:
                return t["id"]
    raise StandError(f"тариф {flavor} не найден в GET /tariffs")


def find_image(a: A2) -> str:
    for fam in a.call("GET", "/images")["families"].values():
        for v in fam.get("versions", []):
            if v.get("name") == IMAGE:
                return v["id"]
    raise StandError(f"образ {IMAGE} не найден в GET /images")


def find_ssh_key(a: A2, name: str = SSH_KEY_NAME) -> int:
    for k in a.call("GET", "/ssh-keys"):
        if k.get("name") == name:
            return k["id"]
    raise StandError(f"ssh-ключ {name} не внесён в кабинет A2 (паспорт servers/a2-test)")


def find_volume_type(a: A2):
    types = a.call("GET", "/resources").get("volume_types", [])
    ssd = [t for t in types if t.get("cinder_type") == "ssd"]
    return (ssd or types)[0]["id"] if (ssd or types) else None


def cmd_create(a: A2, state: Path, name: str, ttl_min: int, flavor: str, idle_min: int):
    net, group = find_infra(a)
    disk = {"size_gb": DISK_GB}
    vt = find_volume_type(a)
    if vt is not None:
        disk["volume_type_id"] = vt
    body = {"project_id": a.project, "tariff_id": find_tariff(a, flavor), "image_id": find_image(a),
            "username": VM_USER, "hostname": name, "extra_disks": [disk], "network_ids": [net["openstack_network_id"]],
            "security_group_ids": [group["id"]], "assign_public_ip": True, "password_auth": False,
            "public_key_auth": True, "ssh_key_ids": [find_ssh_key(a)]}
    srv = a.call("POST", "/servers", body)
    (state / "id").write_text(str(srv["id"]))
    # имя — сразу за созданием: ВМ без имени уборщик считает сиротой через ORPHAN_S
    (state / "name").write_text(name)
    a.call("PATCH", f"/servers/{srv['id']}", {"name": name, "comment": comment(ttl_min, idle_min, None)})
    print(f"ВМ {name}: заказана ({flavor}, срок {ttl_min} мин, простой {idle_min} мин)")


def cmd_exists(a: A2, name: str):
    sys.exit(0 if any(s.get("name") == name for s in a.servers()) else 1)


def task_vms(a: A2, task: str, kind: str) -> list[dict]:
    """ВМ задачи по имени (R2, R20): сессия — `e2e-<задача>-s-<время>`, `run` — `e2e-<задача>-<время>[-<4 hex>]`."""
    t = re.escape(task)
    pat = rf"^e2e-{t}-s-\d{{8}}-\d{{6}}$" if kind == "session" else rf"^e2e-{t}-\d{{8}}-\d{{6}}(-[0-9a-f]{{4}})?$"
    return [s for s in a.servers() if re.match(pat, str(s.get("name") or ""))
            and s.get("status") not in ("deleted", "deleting")]


def cmd_find(a: A2, state: Path, task: str, kind: str, name: str = ""):
    vms = task_vms(a, task, kind)
    if name:
        vms = [s for s in vms if s.get("name") == name]
    if not vms:
        sys.exit(4)
    if len(vms) > 1:
        for s in sorted(vms, key=lambda x: str(x.get("name"))):
            print(s.get("name"))
        sys.exit(5)
    s = vms[0]
    (state / "id").write_text(str(s["id"]))
    (state / "name").write_text(str(s["name"]))
    print(s["name"])


def sid_of(state: Path) -> str:
    p = state / "id"
    if not p.exists():
        raise StandError("ВМ прогона не создана")
    return p.read_text().strip()


def cmd_wait(a: A2, state: Path, timeout: float):
    sid = sid_of(state)
    deadline = time.monotonic() + timeout
    last = ""
    while True:
        s = a.server(sid) or {}
        st = f"{s.get('status')}/{s.get('power_state')}"
        if st != last:
            print(f"ВМ: {st}", flush=True)
            last = st
        if s.get("status") in ("failed", "error"):
            raise StandError(f"ВМ не создана: статус {s.get('status')}")
        if s.get("status") == "active" and s.get("power_state") == "on" and s.get("public_ip"):
            (state / "ip").write_text(str(s["public_ip"]))
            write_mask(a, state, s)
            return
        if time.monotonic() >= deadline:
            raise StandError(f"ВМ не готова за {timeout:.0f} с: {st}")
        time.sleep(min(10, max(1, deadline - time.monotonic())))


def write_mask(a: A2, state: Path, s: dict):
    """Значения, которые стенд вычищает из вывода и итогов (A7): адреса, id ВМ и проекта."""
    vals = [s.get(k) for k in ("public_ip", "private_ip", "openstack_id", "id")] + [a.project]
    (state / "mask").write_text("".join(f"{v}\n" for v in vals if v is not None and len(str(v)) >= 3))


def cmd_start(a: A2, state: Path, timeout: float):
    s = a.server(sid_of(state)) or {}
    if s.get("power_state") != "on":
        print(f"ВМ: {s.get('status')}/{s.get('power_state')} — включаю", flush=True)
        a.call("POST", f"/servers/{sid_of(state)}/power", {"action": "start"})
    cmd_wait(a, state, timeout)


def cmd_life(a: A2, state: Path):
    s = a.server(sid_of(state))
    if not s:
        raise StandError("ВМ не найдена")
    lf = life_of(s)
    print(int(age_s(s)), lf["ttl"], lf["idle"] or 0)


def cmd_beat(a: A2, state: Path, lost: bool):
    sid = sid_of(state)
    s = a.server(sid)
    if not s:
        raise StandError("ВМ не найдена")
    lf = life_of(s)
    a.call("PATCH", f"/servers/{sid}", {"name": s.get("name"),
                                         "comment": comment(lf["ttl"], lf["idle"], int(time.time()), lost or lf["lost"])})


def cmd_age(a: A2, state: Path):
    s = a.server(sid_of(state))
    if not s:
        raise StandError("ВМ прогона не найдена")
    print(int(age_s(s)))


def delete_server(a: A2, sid, label: str):
    try:
        ips = a.call("GET", f"/servers/{sid}/external-ips") or {}
    except StandError:
        ips = {}
    if isinstance(ips, dict):
        ips = ips.get("result", ips)
        lst = ips.get("external_ips", ips.get("ips", [])) if isinstance(ips, dict) else ips
    else:
        lst = ips
    for ip in lst or []:
        if isinstance(ip, dict) and ip.get("id") is not None:
            a.call("DELETE", f"/servers/{sid}/external-ips/{ip['id']}")
            print(f"{label}: внешний адрес освобождён", flush=True)
    retry_until = time.monotonic() + 180
    while True:
        try:
            a.call("DELETE", f"/servers/{sid}?delete_volumes=1")      # логическое в запросе — 1/0, не true
            break
        except StandError as e:
            # ВМ в переходном состоянии (создаётся) удаление может отклонить — повторять до предела
            if time.monotonic() >= retry_until or not re.search(r": (409|422)\b", str(e)):
                raise
            print(f"{label}: удаление отложено ({str(e).rsplit(': ', 1)[-1][:80]}), повтор", flush=True)
            time.sleep(15)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        s = a.server(sid)
        if not s or s.get("status") in ("deleted",):
            print(f"{label}: удалена", flush=True)
            return
        time.sleep(10)
    raise StandError(f"{label}: не исчезла за 10 мин после удаления")


def cmd_delete(a: A2, state: Path):
    p = state / "id"
    if not p.exists():
        print("ВМ прогона не создавалась — удалять нечего")
        return
    name = (state / "name").read_text().strip() if (state / "name").exists() else "ВМ прогона"
    delete_server(a, p.read_text().strip(), f"ВМ {name}")
    p.unlink()


def cmd_reap(a: A2):
    n = 0
    now = time.time()
    for s in a.servers():
        name = str(s.get("name") or "")
        age = age_s(s)
        if name.startswith("e2e-"):
            lf = life_of(s)
            if age >= lf["ttl"] * 60:
                why = f"старше срока {lf['ttl']} мин"
            elif lf["beat"] and lf["idle"] and not lf["lost"] and now - lf["beat"] >= lf["idle"] * 60:
                why = f"без пульса дольше простоя {lf['idle']} мин"
            else:
                continue
        elif not name.strip():
            if age < ORPHAN_S:
                continue
            name, why = "без имени", f"безымянная старше {ORPHAN_S // 60} мин"
        else:
            continue                                  # чужая ВМ проекта — не наша забота (R8)
        print(f"уборщик: ВМ {name} — {why}, удаляю", flush=True)
        delete_server(a, s["id"], f"ВМ {name}")
        n += 1
    print(f"уборщик: удалено ВМ — {n}")


# --- управляющая ВМ lab-ctl (команды ctl-*): своя группа, постоянная, без ttl/пульса
def ctl_ssh_from() -> str:
    """Адрес владельца для ssh — только из inventory (в вывод не печатается)."""
    v = os.environ.get("LAB_CTL_SSH_FROM", "").strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}(/\d{1,2})?", v):
        die("LAB_CTL_SSH_FROM не задан или не адрес: нужен адрес владельца для ssh (inventory.env lab-ctl)")
    return v


def ctl_rule_is(r: dict, wanted_rule: tuple) -> bool:
    """Фактическое правило — ровно нужное (протокол, remote, оба порта). Один предикат для «добавить» и «снять»:
    правило с тем же нижним портом, но более широким диапазоном нужным не считается и снимается.
    Адресная часть в ответе API — `remote_ip_prefix` (запрос принимает `remote_ip`)."""
    proto, pmin, pmax, remote = wanted_rule
    return (r.get("protocol") == proto and r.get("remote_ip_prefix", r.get("remote_ip")) == remote
            and str(r.get("port_range_min")) == str(pmin) and str(r.get("port_range_max")) == str(pmax))


def ensure_group(a: A2, name: str, description: str, wanted: list) -> dict:
    """Группа безопасности с ровно нужными входящими правилами; лишние входящие снимает (как cmd_infra у e2e-ssh).
    Общая часть для lab-ctl и gitea: поведение ctl-* не меняет (ctl_group вызывает её с прежними правилами)."""
    groups = [g for g in a.groups() if g.get("name") == name]
    if groups:
        g = groups[0]
        print(f"группа {name}: есть")
    else:
        g = a.call("POST", "/security-groups", {"project_id": a.project, "name": name, "description": description})
        print(f"группа {name}: создана")
    g = a.call("GET", f"/security-groups/{g['id']}")
    ingress = [r for r in g.get("rules", []) if r.get("direction") == "ingress"]
    for w in wanted:
        proto, pmin, pmax, remote = w
        if any(ctl_rule_is(r, w) for r in ingress):
            continue
        a.call("POST", f"/security-groups/{g['id']}/rules", {"direction": "ingress", "protocol": proto,
                                                              "port_min": pmin, "port_max": pmax,
                                                              "remote_ip": remote, "ethertype": "IPv4"})
        print(f"группа {name}: правило ingress {proto} {pmin}–{pmax} {'от владельца' if remote != '0.0.0.0/0' else 'от всех'}")
    extra = [r for r in ingress if not any(ctl_rule_is(r, w) for w in wanted)]
    for r in extra:
        a.call("DELETE", f"/security-groups/{g['id']}/rules/{r['id']}")
        print(f"группа {name}: снято лишнее входящее правило")
    return g


def ctl_group(a: A2) -> dict:
    """Группа безопасности lab-ctl с нужными правилами; лишние входящие снимает (как cmd_infra у e2e-ssh)."""
    return ensure_group(a, CTL_GROUP, "lab-ctl: ssh только с адреса владельца, 8443–8452 от всех",
                        [("tcp", 22, 22, ctl_ssh_from()), ("tcp", CTL_PORTS[0], CTL_PORTS[1], "0.0.0.0/0")])


def cmd_ctl_infra(a: A2):
    ctl_group(a)


def cmd_ctl_create(a: A2, state: Path):
    name, flavor = os.environ.get("LAB_CTL_NAME", CTL_NAME), os.environ.get("LAB_CTL_FLAVOR", "m1.2small")
    key_name = os.environ.get("LAB_CTL_SSH_KEY", CTL_SSH_KEY_NAME)
    net, _ = find_infra(a)                       # сеть e2e-net общая с тестовыми ВМ; группа — своя
    if any(s.get("name") == name for s in a.servers()):
        raise StandError(f"ВМ {name} уже есть в проекте — повторное создание запрещено (сверьтесь с владельцем)")
    g = ctl_group(a)
    disk = {"size_gb": CTL_DISK_GB}
    vt = find_volume_type(a)
    if vt is not None:
        disk["volume_type_id"] = vt
    body = {"project_id": a.project, "tariff_id": find_tariff(a, flavor), "image_id": find_image(a),
            "username": VM_USER, "hostname": name, "extra_disks": [disk],
            "network_ids": [net["openstack_network_id"]], "security_group_ids": [g["id"]],
            "assign_public_ip": True, "password_auth": False, "public_key_auth": True,
            "ssh_key_ids": [find_ssh_key(a, key_name)]}
    srv = a.call("POST", "/servers", body)
    (state / "id").write_text(str(srv["id"]))          # id — сразу: потерянный ответ создания не повторять
    a.call("PATCH", f"/servers/{srv['id']}", {"name": name, "comment": "lab-ctl: управляющая ВМ, без срока"})
    (state / "name").write_text(name)
    print(f"ВМ {name}: заказана ({flavor}, без срока; ключ — {key_name})")


def cmd_ctl_wait(a: A2, state: Path, timeout: float):
    cmd_wait(a, state, timeout)


def cmd_ctl_delete(a: A2, state: Path):
    name = os.environ.get("LAB_CTL_NAME", CTL_NAME)
    if (state / "id").exists():
        delete_server(a, (state / "id").read_text().strip(), f"ВМ {name}")
        (state / "id").unlink()
        return
    vms = [s for s in a.servers() if s.get("name") == name]
    if len(vms) != 1:
        raise StandError(f"ВМ {name} в проекте: {len(vms)} — удаление по state/<id> или после сверки с владельцем")
    delete_server(a, vms[0]["id"], f"ВМ {name}")


# --- постоянная ВМ Gitea (команды gitea-*): своя группа, публично только 443, без ttl/пульса
def gitea_ssh_from() -> str:
    """Адрес владельца для ssh — ровно один IPv4 /32 из GITEA_SSH_FROM (в вывод не печатается)."""
    v = os.environ.get("GITEA_SSH_FROM", "").strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/32", v):
        die("GITEA_SSH_FROM не задан или не адрес /32: нужен адрес владельца для ssh (inventory.env gitea)")
    return v


def gitea_group(a: A2) -> dict:
    """Группа безопасности gitea: ingress tcp 22 только с адреса владельца (/32) и tcp 443 от всех; больше ничего.
    Принадлежность — только по описанию (маркер GITEA_GROUP_DESC): группа с тем же именем без маркера или несколько
    таких групп — STOP до мутаций, чужую группу не правим (в отличие от ctl/e2e-групп, здесь имя мог занять кто-то другой)."""
    ssh_from = gitea_ssh_from()
    found = [g for g in a.groups() if g.get("name") == GITEA_GROUP]
    if len(found) > 1:
        raise StandError(f"групп {GITEA_GROUP} в проекте: {len(found)} — неоднозначно, STOP (сверьтесь с владельцем)")
    if found:
        g = a.call("GET", f"/security-groups/{found[0]['id']}")
        if str(g.get("description") or "") != GITEA_GROUP_DESC:
            raise StandError(f"группа {GITEA_GROUP} существует без маркера neral-gitea — чужая, не трогаю; STOP")
        print(f"группа {GITEA_GROUP}: есть")
    else:
        g = a.call("POST", "/security-groups", {"project_id": a.project, "name": GITEA_GROUP,
                                                "description": GITEA_GROUP_DESC})
        print(f"группа {GITEA_GROUP}: создана")
    wanted = [("tcp", 22, 22, ssh_from), ("tcp", GITEA_HTTPS_PORT, GITEA_HTTPS_PORT, "0.0.0.0/0")]
    ingress = [r for r in g.get("rules", []) if r.get("direction") == "ingress"]
    for w in wanted:
        proto, pmin, pmax, remote = w
        if any(ctl_rule_is(r, w) for r in ingress):
            continue
        a.call("POST", f"/security-groups/{g['id']}/rules", {"direction": "ingress", "protocol": proto,
                                                              "port_min": pmin, "port_max": pmax,
                                                              "remote_ip": remote, "ethertype": "IPv4"})
        print(f"группа {GITEA_GROUP}: правило ingress {proto} {pmin}–{pmax} {'от владельца' if remote != '0.0.0.0/0' else 'от всех'}")
    for r in ingress:
        if not any(ctl_rule_is(r, w) for w in wanted):
            a.call("DELETE", f"/security-groups/{g['id']}/rules/{r['id']}")
            print(f"группа {GITEA_GROUP}: снято лишнее входящее правило")
    return g


def cmd_gitea_infra(a: A2):
    gitea_group(a)


def cmd_gitea_create(a: A2, state: Path):
    """Заказать ВМ gitea. Намерение (<state>/gitea-create.intent) пишется ДО запроса; после ответа — id сразу.
    Повторный вызов с тем же state при отсутствии id (потерянный ответ/неизвестный результат) запрещён:
    сверка с владельцем по `status`, intent снимает только оператор вручную — автоповтора нет."""
    intent = state / GITEA_CREATE_INTENT
    if intent.exists() and not (state / "id").exists():
        raise StandError("create уже был начат с этим state, результат неизвестен (нет id) — повтор запрещён: "
                         "сверьте ВМ через `status` с владельцем; intent снимает оператор")
    if (state / "id").exists():
        raise StandError("в state уже есть id ВМ gitea — повторное создание запрещено")
    key_name = os.environ.get("GITEA_SSH_KEY", SSH_KEY_NAME)
    net, _ = find_infra(a)                       # сеть e2e-net общая с тестовыми ВМ; группа — своя
    if any(s.get("name") == GITEA_VM_NAME for s in a.servers()):
        raise StandError(f"ВМ {GITEA_VM_NAME} уже есть в проекте — повторное создание запрещено (сверьтесь с владельцем)")
    g = gitea_group(a)
    disk = {"size_gb": GITEA_VM_DISK_GB}
    vt = find_volume_type(a)
    if vt is not None:
        disk["volume_type_id"] = vt
    body = {"project_id": a.project, "tariff_id": find_tariff(a, GITEA_VM_FLAVOR), "image_id": find_image(a),
            "username": VM_USER, "hostname": GITEA_VM_NAME, "extra_disks": [disk],
            "network_ids": [net["openstack_network_id"]], "security_group_ids": [g["id"]],
            "assign_public_ip": True, "password_auth": False, "public_key_auth": True,
            "ssh_key_ids": [find_ssh_key(a, key_name)]}
    state.mkdir(parents=True, exist_ok=True)
    intent.write_text("create requested; result unknown until id file appears\n")
    srv = a.call("POST", "/servers", body)
    (state / "id").write_text(str(srv["id"]))          # id — сразу: потерянный ответ создания не повторять
    a.call("PATCH", f"/servers/{srv['id']}", {"name": GITEA_VM_NAME, "comment": GITEA_VM_COMMENT})
    (state / "name").write_text(GITEA_VM_NAME)
    intent.unlink()
    print(f"ВМ {GITEA_VM_NAME}: заказана ({GITEA_VM_FLAVOR}, без срока; ключ — {key_name})")


def cmd_gitea_wait(a: A2, state: Path, timeout: float):
    cmd_wait(a, state, timeout)


def cmd_gitea_delete(a: A2, state: Path):
    """Удаление только по точному id из state, имени `gitea` и комментарию принадлежности; поиск по имени не делается."""
    p = state / "id"
    if not p.exists():
        raise StandError("ВМ gitea в state нет — удаление только по state/<id> после сверки с владельцем")
    sid = p.read_text().strip()
    s = a.server(sid)
    if not s:
        raise StandError("ВМ из state не найдена — сверьтесь с владельцем, ничего не удалено")
    if s.get("name") != GITEA_VM_NAME or str(s.get("comment") or "") != GITEA_VM_COMMENT:
        raise StandError("ВМ из state не наша gitea (имя/комментарий не совпали) — ничего не удалено")
    delete_server(a, sid, f"ВМ {GITEA_VM_NAME}")
    p.unlink()


def cmd_status(a: A2):
    srvs = a.servers()
    now = time.time()
    for s in srvs:
        lf = life_of(s)
        age = age_s(s)
        head = f"{s.get('name') or '(без имени)'}\t{s.get('status')}/{s.get('power_state')}\t{int(age // 60)} мин"
        if lf["beat"] and lf["idle"]:
            idle_left = max(0, int((lf["idle"] * 60 - (now - lf["beat"])) // 60))
            ttl_left = max(0, int((lf["ttl"] * 60 - age) // 60))
            print(f"{head}\tпростой {idle_left} мин\tсрок {ttl_left} мин{chr(9) + 'связь потеряна' if lf['lost'] else ''}")
        else:
            print(f"{head}\tсрок {lf['ttl']} мин")
    print(f"ВМ проекта: {len(srvs)}; публичных адресов тенанта занято: {a.floating_used()}")


def main(argv: list[str]):
    if not argv:
        die(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "key":
        return cmd_key()
    try:
        a = A2()
        if cmd == "infra":
            cmd_infra(a)
        elif cmd == "create":
            cmd_create(a, Path(args[0]), args[1], int(args[2]), args[3], int(args[4]))
        elif cmd == "exists":
            cmd_exists(a, args[0])
        elif cmd == "find":
            cmd_find(a, Path(args[0]), args[1], args[2], *args[3:4])
        elif cmd == "wait":
            cmd_wait(a, Path(args[0]), float(args[1]))
        elif cmd == "start":
            cmd_start(a, Path(args[0]), float(args[1]))
        elif cmd == "age":
            cmd_age(a, Path(args[0]))
        elif cmd == "life":
            cmd_life(a, Path(args[0]))
        elif cmd == "beat":
            cmd_beat(a, Path(args[0]), args[1:2] == ["lost"])
        elif cmd == "delete":
            try:
                cmd_delete(a, Path(args[0]))
            except StandError as e:
                die(str(e), 3)
        elif cmd == "reap":
            cmd_reap(a)
        elif cmd == "status":
            cmd_status(a)
        elif cmd == "ctl-infra":
            cmd_ctl_infra(a)
        elif cmd == "ctl-create":
            cmd_ctl_create(a, Path(args[0]))
        elif cmd == "ctl-wait":
            cmd_ctl_wait(a, Path(args[0]), float(args[1]))
        elif cmd == "ctl-delete":
            try:
                cmd_ctl_delete(a, Path(args[0]))
            except StandError as e:
                die(str(e), 3)
        elif cmd == "gitea-infra":
            cmd_gitea_infra(a)
        elif cmd == "gitea-create":
            cmd_gitea_create(a, Path(args[0]))
        elif cmd == "gitea-wait":
            cmd_gitea_wait(a, Path(args[0]), float(args[1]))
        elif cmd == "gitea-delete":
            try:
                cmd_gitea_delete(a, Path(args[0]))
            except StandError as e:
                die(str(e), 3)
        else:
            die(f"неизвестная команда {cmd}")
    except StandError as e:
        die(str(e))


if __name__ == "__main__":
    main(sys.argv[1:])
