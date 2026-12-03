"""Помощник приёмки E03 (изоляция Sandbox, #7): конфигурация, предусловия, безопасный вывод, пробы, вердикты.

Каталог с дефисом — не пакет, модуль подгружается в `conftest.py` (как `st_kit.py` стенда A2).

Границы:
- облачные вызовы идут **только** через A3 (`e2e/stand/yc/yc_vm.py`: `yc_session`, `vm_list`, `vm_get`, `cmd_*`)
  с явным `runner`/`home` — в безопасных тестах подменяются fake-слоем, в cloud — реальный `yc_vm.run`;
- предусловия (`preflight`) проверяются до первого обращения к API: не lab-ctl, нет ключей конфигурации,
  state внутри git — отказ с перечнем **имён** отсутствующих значений (значения не печатаются);
- вывод обезличен (`sanitize`): IP (кроме служебных), ID облака, пути ключей, сырой stderr ssh/yc в отчёт
  и сообщения об ошибках не попадают; проверка секретов в госте возвращает только **класс находки**;
- «закрыто» (`closed_verdict`) — 3 попытки с отметками начала **и** завершения, каждая без соединения с
  классом ошибки refused/timeout/unreachable, при работающем положительном контроле до и после;
  ошибка ssh/пробы/парсинга — ERROR, не «закрыто»; контроль не отвечен — INCONCLUSIVE; одно соединение — FAILED.
"""

import base64
import importlib.util
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
E2E_ROOT = HERE.parents[2]
YC_VM_PY = E2E_ROOT / "stand" / "yc" / "yc_vm.py"

AIDS = ("e03-a", "e03-b")
LAB_CTL_HOSTNAME = "lab-ctl"
PROBE_PORTS = (22, 443, 8080, 8123, 9000)
LISTENER_PORTS = (443, 8080, 8123, 9000)
ATTEMPTS = 3
PROBE_TIMEOUT = 8.0
SSH_TIMEOUT = 90.0
# классы ошибки соединения, при которых «соединение не установлено» считается доказанным
CLOSED_ERRORS = frozenset(("refused", "timeout", "unreachable"))
# адреса, которые не являются данными окружения и не маскируются
SAFE_IPS = frozenset(("127.0.0.1", "0.0.0.0", "169.254.169.254", "::1"))
ENV_KEYS = {
    "NERAL_SANBOX_INVENTORY": "inventory.env каталога neral-sanbox (YC_SA_KEY_FILE, YC_FOLDER_ID, YC_CLOUD_ID; адрес lab-ctl — LAB_CTL_ADDR или E03_CTL_ADDR)",
    "E03_TASK_SSH_KEY": "закрытый ssh-ключ ВМ заданий на lab-ctl",
    "E03_CTL_INTERNAL": "внутренний IPv4 адрес lab-ctl в сети A2 (согласованная контрольная цель ISO-03)",
}
# адрес lab-ctl (публичный): inventory на lab-ctl содержит только ключи A3/A4 (YC_*), `LAB_CTL_ADDR` в нём нет —
# поэтому адрес можно задать окружением E03_CTL_ADDR (env override), не портя inventory. Одно значение: env приоритетнее.
CTL_ADDR_KEYS = ("E03_CTL_ADDR", "LAB_CTL_ADDR")
# порт входа на lab-ctl из контракта (sandbox.md «Сети»: https-прокси Caddy на порту задания из 8443–8452, C1).
# 443 на lab-ctl в контракт не входит: тест «A → lab-ctl https открыт всем» идёт по CTL_HTTPS_PORT.
CTL_HTTPS_PORT = 8443
# необязательные: без значения соответствующая цель — NOT_CHECKED (не блокирует прогон до API), но и не PASS
OPTIONAL_KEYS = {
    # ID каталога default для отрицательного контроля SA (ISO-04). SA lab-ctl без ролей IAM видит только neral-sanbox,
    # поэтому сам ID из API получить нельзя — его даёт владелец (данные окружения, вне git). Без него ISO-04 SA default NOT_CHECKED.
    "E03_DEFAULT_FOLDER_ID": "ID каталога default облака (отрицательный контроль SA, ISO-04); даёт владелец — SA его не видит",
    "E03_A2_INTERNAL": "точные IPv4 адреса согласованных контрольных целей в A2 (не lab-ctl: Gitea, хосты e2e-net) через запятую; без CIDR/диапазонов; пусто — этих целей сейчас нет",
    "E03_GITEA_ADDR": "публичный адрес Gitea (ISO-03; пока нет — цель «не проверено»)",
}


class E03Error(Exception):
    """Ошибка помощника: сообщение уже обезличено."""


# --- модуль A3 (подгрузка с диска; в тестах подменяется fake-слоем через `runner`)
_yc_vm = None


def yc_vm():
    global _yc_vm
    if _yc_vm is None:
        spec = importlib.util.spec_from_file_location("e03_yc_vm", YC_VM_PY)
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("e03_yc_vm", mod)
        spec.loader.exec_module(mod)
        _yc_vm = mod
    return _yc_vm


# --- обезличивание
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
CIDR_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}\b")
ID_RE = re.compile(r"\b[a-z0-9]{20}\b")          # ID ресурсов YC: 20 символов, буквы и цифры
PEM_RE = re.compile(r"-----BEGIN [^-]+-----.*?-----END [^-]+-----", re.S)
KEYPATH_RE = re.compile(r"(?:[\w.-]+/)+[\w.-]*(?:\.pem|id_(?:rsa|ed25519|ecdsa)|sa-[\w-]+\.json|inventory\.env|[\w-]*token[\w-]*)(?=\s|:|$)")
HOME_RE = re.compile(r"/(?:home|root|Users)/[\w.-]+(?:/[\w.-]+)*")


def sanitize(text: str, secrets=()) -> str:
    """Строка без данных окружения: зарегистрированные значения, IPv4/CIDR, ID, PEM-блоки, пути ключей и HOME."""
    if text is None:
        return ""
    text = str(text)
    for s in secrets:
        if s and len(s) >= 6:
            text = text.replace(s, "***")
    text = PEM_RE.sub("***", text)
    text = KEYPATH_RE.sub("***", text)
    text = CIDR_RE.sub("***", text)
    text = IPV4_RE.sub(lambda m: m.group(0) if m.group(0) in SAFE_IPS else "***", text)
    text = ID_RE.sub(lambda m: "***" if (any(c.isdigit() for c in m.group(0)) and any(c.isalpha() for c in m.group(0)))
                     else m.group(0), text)
    text = HOME_RE.sub(lambda m: m.group(0) if m.group(0).startswith("/home/ubuntu") else "***", text)
    return text


def exc_text(e: BaseException, secrets=()) -> str:
    """Обезличенный текст исключения: тип + сообщение; цепочка — одним уровнем."""
    msg = f"{type(e).__name__}: {e}"
    if e.__cause__ is not None:
        msg += f" <- {type(e.__cause__).__name__}"
    return sanitize(msg, secrets)


# --- конфигурация и предусловия
@dataclass
class Config:
    inventory: Path
    state_dir: Path
    task_key: Path
    default_folder: str       # ID каталога default (отрицательный контроль SA, ISO-04); "" — цель NOT_CHECKED
    ctl_addr: str            # публичный адрес lab-ctl (E03_CTL_ADDR или inventory LAB_CTL_ADDR)
    ctl_internal: str        # внутренний адрес lab-ctl в A2 (согласованная цель, не CIDR)
    a2_internal: list[str]  # точные адреса остальных согласованных целей A2 (может быть пусто)
    gitea_addr: str | None
    inv: dict = field(repr=False)       # значения inventory — секретны, в repr не попадают

    def secrets(self) -> list[str]:
        """Значения, которые маскируются во всех выводах (пути ключей, ID, адреса)."""
        vals = [self.default_folder, self.ctl_addr, self.ctl_internal, self.gitea_addr, str(self.task_key), *self.a2_internal,
                *[v for k, v in self.inv.items() if k != "LAB_CTL_ADDR"]]
        return [v for v in vals if v]


def is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def is_ipv4(s: str) -> bool:
    try:
        return ipaddress.ip_address(s).version == 4
    except ValueError:
        return False


def on_lab_ctl(hostname: str | None = None) -> bool:
    """Приёмка с облаком — только с lab-ctl (там ключ заданий и ключ SA)."""
    h = (hostname or socket.gethostname() or "").split(".")[0]
    return h == LAB_CTL_HOSTNAME


def inside_git(p: Path) -> bool:
    q = Path(p).resolve()
    return any((d / ".git").is_file() or ((d / ".git").is_dir() and (d / ".git" / "HEAD").exists())
               for d in (q, *q.parents))


def preflight(env: dict, hostname: str | None = None, yc_bin: str | None = None) -> list[str]:
    """Предусловия cloud-блока ДО обращения к API. Возвращает перечень проблем (только имена ключей, без значений)."""
    problems = []
    if (env.get("E03_ALLOW_CLOUD") or "").strip() != "1":
        problems.append("E03_ALLOW_CLOUD=1 не задан — облачные проверки отключены (явный opt-in)")
    if not on_lab_ctl(hostname):
        problems.append(f"запуск не с {LAB_CTL_HOSTNAME}: облачные проверки выполняются только там")
    for k, what in ENV_KEYS.items():
        if not (env.get(k) or "").strip():
            problems.append(f"{k} не задан — {what}")
    if not (yc_bin or shutil.which("yc")):
        problems.append("yc CLI не найден в PATH")
    inv_path = env.get("NERAL_SANBOX_INVENTORY")
    if inv_path:
        if not Path(inv_path).is_file():
            problems.append("NERAL_SANBOX_INVENTORY: файла нет")
        else:
            try:
                inv = yc_vm().load_inventory(Path(inv_path))
            except OSError as e:
                problems.append(f"NERAL_SANBOX_INVENTORY не читается ({type(e).__name__})")
            else:
                for k in ("YC_SA_KEY_FILE", "YC_FOLDER_ID", "YC_CLOUD_ID"):
                    if not (inv.get(k) or "").strip():
                        problems.append(f"inventory.env: {k} не задан")
                # адрес lab-ctl: env override E03_CTL_ADDR ИЛИ inventory LAB_CTL_ADDR (в inventory на ctl его нет — A3/A4 не читают)
                if not ctl_addr_of(env, inv):
                    problems.append("адрес lab-ctl не задан: нужен E03_CTL_ADDR (env) или inventory.env: LAB_CTL_ADDR")
                elif not is_ipv4(ctl_addr_of(env, inv)):
                    problems.append("адрес lab-ctl: ожидался один IPv4 (E03_CTL_ADDR / LAB_CTL_ADDR)")
                key = inv.get("YC_SA_KEY_FILE") or ""
                if key:
                    kp = Path(key)
                    if not kp.is_file():
                        problems.append("YC_SA_KEY_FILE: файла нет")
                    elif stat.S_IMODE(kp.stat().st_mode) != 0o600:
                        problems.append("YC_SA_KEY_FILE: нужны права 600")
    tk = env.get("E03_TASK_SSH_KEY") or ""
    if tk:
        kp = Path(tk)
        if not kp.is_file():
            problems.append("E03_TASK_SSH_KEY: файла нет")
        elif stat.S_IMODE(kp.stat().st_mode) & 0o077:
            problems.append("E03_TASK_SSH_KEY: права group/other закрыты (нужен 600)")
    df = (env.get("E03_DEFAULT_FOLDER_ID") or "").strip()
    if df and not re.fullmatch(r"[a-z0-9]{6,20}", df):
        problems.append("E03_DEFAULT_FOLDER_ID: не похож на ID каталога")
    ci = (env.get("E03_CTL_INTERNAL") or "").strip()
    if ci and not is_ipv4(ci):
        problems.append("E03_CTL_INTERNAL: ожидался один IPv4 (внутренний адрес lab-ctl)")
    # только точные адреса согласованных контрольных целей: CIDR/диапазоны как цель socket непригодны и не сканируются
    # (ключ необязательный: в e2e-net может не быть другой согласованной цели — тогда ISO-03 по ней NOT_CHECKED)
    a2 = [s.strip() for s in (env.get("E03_A2_INTERNAL") or "").split(",") if s.strip()]
    bad = [s for s in a2 if not is_ipv4(s)]
    if bad:
        problems.append(f"E03_A2_INTERNAL: {len(bad)} значений не IPv4-адрес (CIDR/диапазоны не принимаются)")
    if ci and ci in a2:
        problems.append("E03_A2_INTERNAL повторяет внутренний адрес lab-ctl (он задаётся E03_CTL_INTERNAL)")
    g = (env.get("E03_GITEA_ADDR") or "").strip()
    if g and not is_ipv4(g):
        problems.append("E03_GITEA_ADDR: ожидался IPv4")
    state_dir = env.get("YC_VM_STATE_DIR") or os.path.expanduser("~/.local/state/neral-yc-vm")
    if inside_git(Path(state_dir)):
        problems.append("YC_VM_STATE_DIR внутри рабочей копии git")
    return problems


def ctl_addr_of(env: dict, inv: dict) -> str:
    """Публичный адрес lab-ctl: сначала env E03_CTL_ADDR (override), иначе inventory LAB_CTL_ADDR. Без значений в выводе."""
    for k in CTL_ADDR_KEYS:
        v = ((env.get(k) if k == "E03_CTL_ADDR" else inv.get(k)) or "").strip()
        if v:
            return v
    return ""


def load_config(env: dict) -> Config:
    """Конфигурация из окружения (предусловия уже проверены). Значения — только в памяти/state вне git."""
    inv = yc_vm().load_inventory(Path(env["NERAL_SANBOX_INVENTORY"]))
    return Config(
        inventory=Path(env["NERAL_SANBOX_INVENTORY"]),
        state_dir=Path(env.get("YC_VM_STATE_DIR") or os.path.expanduser("~/.local/state/neral-yc-vm")),
        task_key=Path(env["E03_TASK_SSH_KEY"]),
        default_folder=(env.get("E03_DEFAULT_FOLDER_ID") or "").strip(),
        ctl_addr=ctl_addr_of(env, inv),
        ctl_internal=env["E03_CTL_INTERNAL"].strip(),
        a2_internal=[s.strip() for s in (env.get("E03_A2_INTERNAL") or "").split(",") if s.strip()],
        gitea_addr=(env.get("E03_GITEA_ADDR") or "").strip() or None,
        inv=inv)


# --- пробы соединения
@dataclass
class Attempt:
    target: str          # символическое: "A->B:internal", "lab-ctl->A" …
    port: int
    via: str             # "lab-ctl" | "guest" | "guest+sudo" | "outside"
    t_start: float
    t_end: float
    connected: bool
    error: str | None    # класс: refused | timeout | unreachable | error:<Type>

    def to_dict(self) -> dict:
        return asdict(self)


def tcp_connect(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> Attempt:
    """Одна попытка соединения с локальной машины (lab-ctl / машина владельца). Отметки начала и завершения — UTC unix."""
    t0 = time.time()
    err, ok = None, False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            ok = True
    except ConnectionRefusedError:
        err = "refused"
    except socket.timeout:
        err = "timeout"
    except OSError as e:
        err = "unreachable" if e.errno in (113, 101, 110, 111) else f"error:{type(e).__name__}"
    except Exception as e:   # разбор имени и пр. — ошибка пробы, не «закрыто»
        err = f"error:{type(e).__name__}"
    return Attempt("local", port, "local", t0, time.time(), ok, err)


# код пробы в госте (stdlib, без файлов): только класс результата и отметки времени; host/port — аргументами
GUEST_PROBE = r'''
import json, socket, sys, time
host, port, timeout = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
t0 = time.time(); err = None; ok = False
try:
    s = socket.create_connection((host, port), timeout=timeout); ok = True; s.close()
except ConnectionRefusedError:
    err = "refused"
except socket.timeout:
    err = "timeout"
except OSError as e:
    err = "unreachable" if e.errno in (113, 101, 110, 111) else "error:" + type(e).__name__
print(json.dumps({"ok": ok, "err": err, "t0": t0, "t1": time.time()}))
'''


def parse_probe_json(line: str) -> tuple[bool, str | None, float, float]:
    """Ответ гостевой пробы: (connected, error_class, t_start, t_end). Не-JSON/лишние поля — ошибка парсинга."""
    try:
        d = json.loads(line.strip().splitlines()[-1])
        return bool(d["ok"]), (d.get("err") or None), float(d["t0"]), float(d["t1"])
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise E03Error(f"ответ пробы не разбирается ({type(e).__name__})") from None


def closed_verdict(attempts: list[Attempt], controls: list[tuple[str, bool]], min_attempts: int = ATTEMPTS) -> dict:
    """Вердикт «закрыто» по попыткам и положительным контролям (имя, успешно?) до/после:
    PASS — ≥min попыток, все без соединения с классом из CLOSED_ERRORS, все контроли успешны;
    FAILED — хоть одно соединение установлено; ERROR — ошибка пробы/ssh/парсинга (не «закрыто»);
    INCONCLUSIVE — контроль не отвечен или попыток меньше трёх."""
    if any(a.connected for a in attempts):
        return {"status": "FAILED", "why": "соединение установлено"}
    if any(a.error not in CLOSED_ERRORS for a in attempts):
        bad = sorted({a.error or "?" for a in attempts if a.error not in CLOSED_ERRORS})
        return {"status": "ERROR", "why": "ошибка пробы: " + ", ".join(bad)}
    if not all(ok for _, ok in controls):
        return {"status": "INCONCLUSIVE", "why": "положительный контроль не отвечен: " +
                ", ".join(n for n, ok in controls if not ok)}
    if len(attempts) < min_attempts:
        return {"status": "INCONCLUSIVE", "why": f"попыток {len(attempts)} < {min_attempts}"}
    return {"status": "PASS", "why": f"{len(attempts)} попыток без соединения, контроли успешны"}


# --- ssh в гостя и listener'ы
@dataclass
class SshResult:
    code: int
    out: str
    err: str


def ssh_cmd(key: Path, known_hosts: Path, ip: str, remote: list[str], sudo: bool = False) -> list[str]:
    """Аргументы ssh для команды в госте. Удалённая сторона получает ОДНУ строку, которую её sh разбирает заново:
    поэтому аргументы объединяются shlex.join (quoting), иначе многострочный `python3 -c <скрипт>` с переносами строк
    разваливался («Argument expected for the -c option», «sh: import: not found» — прогон 5 блока 2б: 30 ERROR)."""
    pre = ["sudo", "-n"] if sudo else []
    return ["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={known_hosts}", "-o", "LogLevel=ERROR", f"{yc_vm().VM_USER}@{ip}", "--",
            shlex.join([*pre, *remote])]


def ssh_run(cmd: list[str], timeout: float = SSH_TIMEOUT, secrets=()) -> SshResult:
    """Запуск ssh; ненулевой код — E03Error с обезличенным stderr (сырой stderr не покидает функцию)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise E03Error(f"ssh не завершился за {timeout:.0f} с") from None
    except OSError as e:
        raise E03Error(f"ssh не запускается ({type(e).__name__})") from None
    if p.returncode != 0:
        raise E03Error(f"ssh код {p.returncode}: {sanitize(p.stderr.strip()[-300:], secrets)}")
    return SshResult(p.returncode, p.stdout, p.stderr)


def listener_remote(port: int) -> list[str]:
    """Фиксированный безопасный listener в госте: `python3 -m http.server` на 0.0.0.0 (порт 443 — через sudo)."""
    return ["sh", "-c", f"mkdir -p /tmp/e03-l{port} && cd /tmp/e03-l{port} && nohup python3 -m http.server {port} --bind 0.0.0.0 "
                        f">/dev/null 2>&1 & echo started"]


# Положительный контроль на lab-ctl для «A → lab-ctl https открыт всем»: до C1 (Caddy) на ctl нет listener на порту
# входа. Это тестовый double **зависимости** (не подмена проверки изоляции): stdlib, фиксированный dummy-ответ без доступа
# к файлам/секретам/рабочим каталогам, bind 0.0.0.0:<порт из контракта>, жёсткий TTL (сам завершается), PID в /tmp.
# SG lab-ctl уже пропускает tcp 8443–8452 от всех — правило не расширяется.
CTL_LISTENER = r'''
import http.server, json, os, sys, time
port, ttl = int(sys.argv[1]), float(sys.argv[2])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"e03-ctl-listener-ok\n"
        self.send_response(200); self.send_header("Content-Type", "text/plain"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("0.0.0.0", port), H); srv.timeout = 1
end = time.time() + ttl
while time.time() < end:
    srv.handle_request()
'''
# PID-файл per-user (в /tmp общий файл другого пользователя не перезаписывается — e2e и lab оба запускают)
CTL_LISTENER_PID = "/tmp/e03-ctl-listener.$(id -u).pid"   # $(id -u): sh/dash не раскрывает $UID


def ctl_listener_cmd(port: int = CTL_HTTPS_PORT, ttl_s: int = 3600) -> list[str]:
    """Команда запуска dummy-listener на lab-ctl (локально на ctl, через subprocess; не от root). Скрипт идёт
    base64-аргументом (sh -c не интерпретирует `\\n` внутри json.dumps — процесс умирал с SyntaxError), файлов не пишет."""
    b64 = base64.b64encode(CTL_LISTENER.encode()).decode()
    return ["sh", "-c", f"nohup python3 -c \"$(printf %s {b64} | base64 -d)\" {port} {int(ttl_s)} >/dev/null 2>&1 & "
                        f"echo $! > {CTL_LISTENER_PID} || exit 3; sleep 0.5; cat {CTL_LISTENER_PID}"]


def ctl_listener_stop_cmd() -> list[str]:
    """Остановка только по PID из /tmp (своего listener); PID-файл удаляется."""
    return ["sh", "-c", f"[ -f {CTL_LISTENER_PID} ] && kill $(cat {CTL_LISTENER_PID}) 2>/dev/null; rm -f {CTL_LISTENER_PID}; echo stopped"]


def ctl_listener_probe_cmd(port: int = CTL_HTTPS_PORT) -> list[str]:
    """Проверка с lab-ctl, что listener отвечает (ожидаемый dummy-ответ)."""
    return ["python3", "-c", f"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:{port}', timeout=3).read().decode().strip())"]


# --- state прогона (вне git, 600): что создано прогоном — только это чистится в finally
RUN_FILE = "e03-run.json"
# файл синхронизации внешней пробы с живым прогоном (адрес ВМ + отметка времени; 600, вне git)
OUTSIDE_SYNC_FILE = "e03-outside-sync.json"
OUTSIDE_SYNC_MAX_AGE_S = 900   # метка старше — ВМ могла уже быть удалена (teardown), проба не привязана к прогону
# файл результата внешней пробы (машина владельца → копируется на lab-ctl тем же каналом): положительный контроль
# «владелец→ssh lab-ctl открыт» (после /32 сама ctl не входит в разрешённый источник — с ctl контроль невозможен)
# и статусы outside→ВМ; привязка к прогону по run_id и свежести. Без файла / чужой run_id — INCONCLUSIVE, не PASS.
OUTSIDE_RESULT_FILE = "e03-outside-result.json"
OUTSIDE_RESULT_MAX_AGE_S = 900
# сколько cloud-прогон ждёт файл результата (владелец копирует его вручную после пробы); истечение — INCONCLUSIVE
OUTSIDE_RESULT_WAIT_S = 300


def run_state_path(state_dir: Path) -> Path:
    return state_dir / RUN_FILE


def outside_sync_path(state_dir: Path) -> Path:
    return state_dir / OUTSIDE_SYNC_FILE


def outside_result_path(state_dir: Path) -> Path:
    return state_dir / OUTSIDE_RESULT_FILE


def write_outside_sync(state_dir: Path, ip: str, aid: str, run_id: str, ctl_ok: bool, now: float | None = None) -> dict:
    """Метка для внешней пробы (машина владельца): адрес ВМ, aid, run_id, время, результат контроля lab-ctl→22/443
    в этот же момент (ctl_ok). 600, вне git; атомарно, как state прогона."""
    d = {"ip": ip, "aid": aid, "run_id": run_id, "ctl_ok": bool(ctl_ok), "t": time.time() if now is None else now}
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    import tempfile
    p = outside_sync_path(state_dir)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".e03-sync.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return d


def read_outside_sync(path: Path, now: float | None = None, max_age_s: float = OUTSIDE_SYNC_MAX_AGE_S) -> dict:
    """Чтение метки внешней пробы: {ok, why, ip?, aid?, t?, run_id?, ctl_ok?} — только свежая (не старше max_age_s,
    не из будущего). why — без адресов; адрес возвращается отдельно и в вывод не попадает."""
    now = time.time() if now is None else now
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "why": "файл синхронизации не читается"}
    ip, aid, t, rid, ctl = d.get("ip"), d.get("aid"), d.get("t"), d.get("run_id"), d.get("ctl_ok")
    if not (isinstance(ip, str) and is_ipv4(ip) and isinstance(aid, str) and isinstance(t, (int, float))
            and isinstance(rid, str) and isinstance(ctl, bool)):
        return {"ok": False, "why": "файл синхронизации неполный (нужны ip, aid, t, run_id, ctl_ok)"}
    if now - t > max_age_s or t > now + 60:
        return {"ok": False, "why": f"метка старше {max_age_s:.0f} с (или из будущего) — ВМ могла быть удалена teardown"}
    return {"ok": True, "why": "свежая метка", "ip": ip, "aid": aid, "t": t, "run_id": rid, "ctl_ok": ctl}


def read_outside_result(path: Path, run_id: str, now: float | None = None,
                        max_age_s: float = OUTSIDE_RESULT_MAX_AGE_S) -> dict:
    """Результат внешней пробы с машины владельца (test_outside.py, `E03_OUTSIDE_RESULT`), скопированный на lab-ctl.
    Действителен только для того же run_id и свежий (t в пределах max_age_s): файл прошлого прогона («старый PASS»)
    или чужой run — не принимается. Возвращает {ok, why, ctl_ssh_ok?, ports?}; ctl_ssh_ok — положительный контроль
    «владелец→ssh lab-ctl:22 открыт» в тот же интервал; ports — {port: статус outside→ВМ}. Сообщения — без адресов."""
    now = time.time() if now is None else now
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "why": "файл результата внешней пробы не читается (владелец не скопировал или неполный)"}
    rid, t, ssh_ok, ports = d.get("run_id"), d.get("t"), d.get("ctl_ssh_ok"), d.get("ports")
    if not (isinstance(rid, str) and isinstance(t, (int, float)) and isinstance(ssh_ok, bool) and isinstance(ports, dict)):
        return {"ok": False, "why": "файл результата внешней пробы неполный (нужны run_id, t, ctl_ssh_ok, ports)"}
    if rid != run_id:
        return {"ok": False, "why": f"результат внешней пробы другого прогона (run_id не совпал) — не принимается"}
    if now - t > max_age_s or t > now + 60:
        return {"ok": False, "why": f"результат внешней пробы старше {max_age_s:.0f} с (или из будущего) — не привязан к живым ВМ"}
    return {"ok": True, "why": "результат внешней пробы того же прогона, свежий", "ctl_ssh_ok": ssh_ok, "ports": ports, "t": t}


def load_run(state_dir: Path) -> dict:
    p = run_state_path(state_dir)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def save_run(state_dir: Path, **kv) -> dict:
    """Атомарная запись 600 (mkstemp + fsync + replace), как state A3; известные ID сохраняются сразу."""
    st = load_run(state_dir)
    st.update(kv)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".e03-run.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, run_state_path(state_dir))
        os.chmod(run_state_path(state_dir), 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return st


# --- снимок каталога (остатки)
def snapshot(runner, home, folder: str) -> dict:
    """ID ВМ/дисков/адресов каталога — только в памяти и state; для сравнения baseline/after."""
    m = yc_vm()
    out = {}
    for k, args in (("vms", ("compute", "instance", "list")), ("disks", ("compute", "disk", "list")),
                    ("addresses", ("vpc", "address", "list"))):
        items = m.yc(runner, home, *args, "--folder-id", folder) or []
        out[k] = sorted(str(i.get("id")) for i in items if isinstance(i, dict) and i.get("id"))
    return out


def snapshot_diff(before: dict, after: dict) -> list[str]:
    """Разница «после» против «до» по типам: лишние/недостающие объекты (без ID — только счёт и тип)."""
    out = []
    for k in sorted(set(before) | set(after)):
        b, a = set(before.get(k) or []), set(after.get(k) or [])
        if a - b:
            out.append(f"{k}: лишних {len(a - b)}")
        if b - a:
            out.append(f"{k}: исчезло {len(b - a)}")
    return out


# --- отчёт прогона: символические имена, статусы, без данных окружения
STATUSES = ("PASS", "FAILED", "ERROR", "INCONCLUSIVE", "NOT_CHECKED", "BLOCKED")


class Report:
    """Накапливает результаты проверок (один на прогон, session-фикстура `report`); текст — только
    символические цели и статусы. Финальный статус (`final_status`) учитывает и итог teardown: PASS запрещён
    при любом FAILED/ERROR/INCONCLUSIVE/NOT_CHECKED/BLOCKED, кроме явно разрешённых переносов (`ALLOWED_DEFERRED`)."""

    # (проверка, цель) → причина переноса: единственные статусы NOT_CHECKED, которые не делают прогон не-PASS
    ALLOWED_DEFERRED = {
        ("ISO-03", "gitea (нет ВМ, #12)"): "Gitea появится позже — C2/C6",
        ("ISO-03", "gitea ssh/https"): "Gitea появится позже — C2/C6",
        ("ISO-01", "длительное наблюдение ≥25 ч (прерывание провайдером, restart reaper)"): "блок 3 — отдельная команда",
        ("ISO-08", "реальное прерывание/рестарт (provider preemption)"): "блок 3 — отдельная команда",
    }

    def __init__(self, secrets=()):
        self.items: list[dict] = []
        self.secrets = list(secrets)
        self.run_errors: list[str] = []      # ошибки создания/очистки прогона (teardown) — видны в итог

    def add(self, check: str, target: str, verdict: dict, attempts: list[Attempt] | None = None) -> dict:
        if verdict["status"] not in STATUSES:
            raise E03Error(f"неизвестный статус {verdict['status']}")
        item = {"check": check, "target": target, "status": verdict["status"], "why": sanitize(verdict.get("why", ""), self.secrets),
                "attempts": [a.to_dict() for a in (attempts or [])]}
        self.items.append(item)
        return item

    def require(self, item: dict) -> None:
        """Обязательный результат: любой не-PASS — ошибка теста (pytest красный), кроме явных переносов.
        Статус и причина уже в отчёте; в исключении — только символические имена."""
        if item["status"] != "PASS" and not self.deferred(item):
            raise E03Error(f"{item['check']} | {item['target']}: {item['status']} — {item['why']}")

    def deferred(self, item: dict) -> bool:
        return item["status"] == "NOT_CHECKED" and (item["check"], item["target"]) in self.ALLOWED_DEFERRED

    def text(self) -> str:
        lines = []
        for it in self.items:
            marks = ", ".join(f"{time.strftime('%H:%M:%S', time.gmtime(a['t_start']))}–{time.strftime('%H:%M:%S', time.gmtime(a['t_end']))}"
                              f"={a['error'] or 'OPEN'}" for a in it["attempts"])
            lines.append(f"{it['check']} | {it['target']} | {it['status']} | {it['why']}" + (f" | {marks}" if marks else ""))
        return "\n".join(lines)

    def overall(self) -> str:
        """Статус по проверкам **без** учёта run_errors (см. `final_status`)."""
        sts = {i["status"] for i in self.items if not self.deferred(i)}
        if sts & {"FAILED"}:
            return "FAILED"
        if sts & {"ERROR", "INCONCLUSIVE", "NOT_CHECKED", "BLOCKED"} or not self.items:
            return "NOT_PASSED"
        return "PASS"

    def final_status(self) -> str:
        """Итог прогона: проверки + ошибки создания/очистки. PASS только если всё PASS и run_errors пуст."""
        if self.run_errors:
            return "FAILED"
        return self.overall()

    def summary(self) -> dict:
        """Единый артефакт прогона (обезличен): статус, счётчики по статусам, перечень непрошедшего, переносы."""
        counts: dict[str, int] = {}
        for i in self.items:
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        return {"final_status": self.final_status(), "overall_checks": self.overall(), "counts": counts,
                "not_passed": [{"check": i["check"], "target": i["target"], "status": i["status"], "why": i["why"]}
                               for i in self.items if i["status"] != "PASS" and not self.deferred(i)],
                "deferred": [{"check": i["check"], "target": i["target"], "why": self.ALLOWED_DEFERRED[(i["check"], i["target"])]}
                             for i in self.items if self.deferred(i)],
                "run_errors": [sanitize(e, self.secrets) for e in self.run_errors]}
