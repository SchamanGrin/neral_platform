#!/usr/bin/env python3
"""Установка внешнего HTTPS-входа задания на `lab_ctl` (#37 блок 2c).

Вход минимальный и обратимый: TLS терминирует Caddy на `lab_ctl` (самоподписанный сертификат
тестового этапа, ADR-032), дальше запрос идёт в SSH-туннель до `127.0.0.1:8080` ВМ задания, где
работает уже проверенный Caddy ВМ (страница задания под basic-auth, `/clickhouse/*`, `/airflow/*`,
`/bi/*`). Пароль страницы проверяет существующий Caddy ВМ — auth на двух слоях не дублируется.
Это не гостевой 443 с закреплённым TLS исходного C1-контракта, а стендовый вариант входа: туннель
шифрован тем же ssh-ключом и закреплённым host key, что и доставка.

Команда `install` проверяет private state, рендерит доверенную конфигурацию ssh (pinned known_hosts,
ключ ВМ задания, BatchMode, без agent forward и remote-команды, `LocalForward` только на `127.0.0.1`)
и Caddyfile входа (`:<entry_port>` из диапазона firewall `lab_ctl` 8443–8452 → порт туннеля), ставит
два systemd-юнита из `lab/deploy/` и печатает только безопасный итог: URL входа, отпечаток
сертификата, пути. Ключи, токены и пароли не печатаются. Запуск (`--start`) — отдельное живое
действие стенда.

Конфигурация задания — private JSON вне git (`0600`) с шестью полями; остальные пути выводятся из
них, чтобы юниты и конфигурация не разошлись:

    {
      "assignment_id": "larch-01",
      "entry_host": "lab-ctl.example.internal",
      "entry_port": 8443,
      "assignment_state": "/var/lib/neral-lab/a3/larch-01.json",
      "ssh_key": "/var/lib/neral-lab/ssh/larch-01",
      "known_hosts": "/var/lib/neral-lab/ssh/known_hosts"
    }

`entry_host` — публичный host `lab_ctl` (имя или IPv4 без схемы, порта, пути и credentials): именно
он попадает в `entry_url` и должен совпадать с SAN сертификата, иначе ссылка покажет адрес ВМ
задания, а curl не пройдёт проверку TLS. Адрес ВМ задания берётся только из `assignment_state` и
идёт в `HostName` туннеля; установка отказывает, если `entry_host` совпал с ним.

Сертификат и ключ TLS лежат в `/var/lib/neral-lab/entry/<assignment_id>/tls/` (`cert.pem` и `key.pem`
0600) — их создаёт оператор стенда командой из `lab/deploy/entry.md`; установка только проверяет и
показывает отпечаток. Файлы входа и туннель принадлежат пользователю `lab` (его же получают юниты);
установка выполняется от root на `lab_ctl`.

Тесты вызывают `install()` с временным `prefix` и тем же uid/gid (без root, Docker, SSH и сети):
подменены только внешние пути, рендер и проверки настоящие.
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import deliver_solution  # noqa: E402  — проверенный endpoint A3 и закреплённый host key
import gitea_api  # noqa: E402  — единый шаблон assignment id

CONFIG_FIELDS = frozenset({"assignment_id", "entry_host", "entry_port", "assignment_state",
                           "ssh_key", "known_hosts"})
MAX_CONFIG_BYTES = 64 * 1024
MAX_CERT_BYTES = 64 * 1024
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
CONFIG_MODE = 0o644
# Диапазон firewall группы `lab_ctl` (devops/servers/lab-ctl/README.md): 8443–8452 от всех.
ENTRY_PORTS = tuple(range(8443, 8453))
# Порт туннеля на loopback `lab_ctl`: производный от порта входа, чтобы оба не разъезжались.
TUNNEL_PORT_OFFSET = 10000
# Caddy ВМ задания публикует только 127.0.0.1:8080 (lab/runtime/compose.yml, порты не открыты).
GUEST_CADDY_HOST = "127.0.0.1"
GUEST_CADDY_PORT = 8080
ENTRY_ROOT = "/var/lib/neral-lab/entry"
SYSTEMD_ROOT = "/etc/systemd/system"
TUNNEL_UNIT = "neral-lab-tunnel@.service"
ENTRY_UNIT = "neral-lab-entry@.service"
UNIT_NAMES = (TUNNEL_UNIT, ENTRY_UNIT)
# LoadState установленного юнита, который systemd в принципе может держать остановленным;
# masked не запускается вовсе. Остальные значения — неопределённый статус входа.
CLOSED_LOAD_STATES = ("loaded", "masked")
SERVICE_USER = "lab"
TLS_DIR = "tls"
TLS_CERT = "cert.pem"
TLS_KEY = "key.pem"
SSH_HOST_ALIAS = "lab-tunnel"
SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"
SUDOERS_DIR = "/etc/sudoers.d"
VISUDO = "/usr/sbin/visudo"
STOP_SUDOERS_PREFIX = "neral-lab-stop-"   # root-owned drop-in: только stop точных юнитов задания
TIMEOUTS = {"systemctl": 120}
PEM_BEGIN = b"-----BEGIN CERTIFICATE-----"
PEM_END = b"-----END CERTIFICATE-----"
# Символы публичного host: буквы, цифры, точка и дефис. Отсекает схему, порт, путь и credentials,
# которые в ссылке и SAN недопустимы.
_HOST_CHARS_RE = re.compile(r"[A-Za-z0-9.-]+")


class EntryError(Exception):
    """Отказ установки входа; текст безопасен для печати (без содержимого state и ключей)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


class EntryConfig:
    """Проверенная конфигурация входа задания: только ID, порт и пути private state."""

    def __init__(self, document):
        self.assignment_id = document["assignment_id"]
        self.entry_host = document["entry_host"]
        self.entry_port = document["entry_port"]
        self.assignment_state = document["assignment_state"]
        self.ssh_key = document["ssh_key"]
        self.known_hosts = document["known_hosts"]

    @property
    def entry_dir(self):
        return "%s/%s" % (ENTRY_ROOT, self.assignment_id)

    @property
    def tunnel_port(self):
        return self.entry_port + TUNNEL_PORT_OFFSET

    @property
    def entry_url(self):
        return "https://%s:%d/" % (self.entry_host, self.entry_port)

    def __repr__(self):
        return "EntryConfig(%r)" % self.assignment_id


def _no_duplicates(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise EntryError("повторяющийся ключ в конфигурации входа", step="config")
        document[key] = value
    return document


def _read_private_json(path, label, uid):
    """Обычный файл 0600 пользователя сервиса, без symlink; больше предела — отказ."""
    raw = _read_private_file(path, label, uid)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise EntryError("%s не разобран (ожидается JSON)" % label, step="config")


def _read_private_file(path, label, uid):
    try:
        info = os.lstat(path)
    except OSError:
        raise EntryError("%s не найден" % label, step="config")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise EntryError("%s должен быть обычным файлом, не symlink" % label, step="config")
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != PRIVATE_FILE_MODE:
        raise EntryError("%s должен принадлежать пользователю %s с правами 0600"
                         % (label, SERVICE_USER), step="config")
    if info.st_size > MAX_CONFIG_BYTES:
        raise EntryError("%s больше предела" % label, step="config")
    try:
        with open(path, "rb") as handle:
            return handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise EntryError("%s не читается" % label, step="config")


def load_entry_config(path, uid):
    """Прочитать конфигурацию входа: allowlist полей, порт из диапазона lab_ctl, абсолютные пути."""
    document = _read_private_json(path, "конфигурация входа", uid)
    if not isinstance(document, dict) or set(document) != CONFIG_FIELDS:
        raise EntryError("конфигурация входа не соответствует формату", step="config")
    assignment_id = document["assignment_id"]
    if not isinstance(assignment_id, str) or not gitea_api.ASSIGNMENT_RE.fullmatch(assignment_id):
        raise EntryError("неверный assignment id в конфигурации входа", step="config")
    validate_entry_host(document["entry_host"])
    entry_port = document["entry_port"]
    if isinstance(entry_port, bool) or not isinstance(entry_port, int) or \
            entry_port not in ENTRY_PORTS:
        # Произвольный порт не открываем: lab_ctl пускает извне только 8443–8452.
        raise EntryError("порт входа вне диапазона lab_ctl %d–%d"
                         % (ENTRY_PORTS[0], ENTRY_PORTS[-1]), step="config")
    for field in ("assignment_state", "ssh_key", "known_hosts"):
        value = document[field]
        if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
            raise EntryError("недопустимый путь в конфигурации: %s" % field, step="config")
    return EntryConfig(document)


def validate_entry_host(value):
    """Публичный host `lab_ctl`: имя хоста или IPv4 без схемы, порта, пути и credentials.

    IPv6 не поддерживается (в URL и SAN его пришлось бы оборачивать в скобки): стенд `lab_ctl`
    адресуется именем или IPv4. Значение проверяется по символам, а не только по шаблону: `@`, `/`
    и `:` отсекают credentials, путь и порт, которые в ссылке недопустимы.
    """
    if not isinstance(value, str) or not value or len(value) > 253:
        raise EntryError("неверный публичный host входа (пусто или длиннее 253 символов)",
                         step="config")
    if not _HOST_CHARS_RE.fullmatch(value):
        raise EntryError("публичный host входа должен быть именем хоста или IPv4 без схемы, "
                         "порта, пути и credentials", step="config")
    labels = value.split(".")
    if len(labels) > 4 and all(label.isdigit() for label in labels):
        raise EntryError("публичный host входа: слишком много числовых меток для IPv4", step="config")
    for label in labels:
        if not label or len(label) > 63 or label[0] == "-" or label[-1] == "-":
            raise EntryError("публичный host входа: недопустимая метка имени", step="config")
    if all(label.isdigit() for label in labels):
        if len(labels) != 4 or any(int(label) > 255 for label in labels):
            raise EntryError("публичный host входа: неверный IPv4", step="config")


def _dest(prefix, absolute):
    if prefix == "/":
        return os.path.normpath(absolute)
    return os.path.normpath(os.path.join(prefix, absolute.lstrip("/")))


def _ensure_private_dir(path, uid, gid):
    if not os.path.lexists(path):
        try:
            os.makedirs(path, PRIVATE_DIR_MODE)
            # режим листового каталога выставляем явно: umask мог сузить/расширить makedirs
            os.chmod(path, PRIVATE_DIR_MODE)
            os.chown(path, uid, gid)
        except OSError:
            raise EntryError("каталог входа не создаётся", step="state")
        return
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise EntryError("каталог входа небезопасен (тип)", step="state")
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != PRIVATE_DIR_MODE:
        raise EntryError("каталог входа небезопасен (владелец/права)", step="state")


def _write_atomic(path, raw, mode, uid, gid):
    """Записать файл атомарно; True — содержимое изменилось (совпавший файл не перезаписывается)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    except OSError:
        raise EntryError("файл входа не читается", step="state")
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise EntryError("файл входа небезопасен (тип)", step="state")
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != mode:
            raise EntryError("файл входа небезопасен (владелец/права)", step="state")
        try:
            with open(path, "rb") as handle:
                if handle.read() == raw:
                    return False
        except OSError:
            raise EntryError("файл входа не читается", step="state")
    temp = path + ".tmp.%d" % os.getpid()
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     mode)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chown(temp, uid, gid)
        os.replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise EntryError("файл входа не записывается", step="state")
    return True


def render_ssh_config(config, endpoint, listen_port=None, host_alias=SSH_HOST_ALIAS,
                      host_key_alias=None):
    """Доверенная конфигурация туннеля: pinned host key, ключ ВМ, forward только на 127.0.0.1.

    Процесс запускается как `ssh -F <этот файл> -N lab-tunnel`: remote-команды и пользовательского
    ssh config нет, `LocalForward` слушает только loopback `lab_ctl` (наружу открыт порт входа).
    `ExitOnForwardFailure` превращает недоступный forward в выход процесса, а не в «живой» туннель
    без проброса; systemd перезапускает процесс.

    `listen_port`/`host_alias`/`host_key_alias` задаёт только операторский туннель просмотра
    (`examiner_review.py`); по умолчанию — туннель кандидатского входа без `HostKeyAlias`.
    `host_key_alias` — имя, за которым host key закреплён в known_hosts: после resume ВМ её
    адрес меняется, а ключ на сохранённом диске — нет, поэтому ssh сверяет ключ сервера с
    существующим pin, а не с новым адресом (TOFU и ssh-keyscan нет).
    """
    lines = [
        "# Сгенерировано lab/scripts/install_entry.py (#37 блок 2c). Не редактировать вручную.",
        "# Задание %s: SSH-туннель до Caddy ВМ задания." % config.assignment_id,
        "Host %s" % host_alias,
        "  HostName %s" % endpoint,
    ]
    if host_key_alias is not None:
        lines.append("  HostKeyAlias %s" % host_key_alias)
    lines += [
        "  Port 22",
        "  User %s" % deliver_solution.PLATFORM_LOGIN,
        "  IdentityFile %s" % config.ssh_key,
        "  IdentitiesOnly yes",
        "  BatchMode yes",
        "  StrictHostKeyChecking yes",
        "  UserKnownHostsFile %s" % config.known_hosts,
        "  GlobalKnownHostsFile /dev/null",
        "  UpdateHostKeys no",
        "  ControlMaster no",
        "  ControlPath none",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  PermitLocalCommand no",
        "  ProxyCommand none",
        "  ExitOnForwardFailure yes",
        "  ServerAliveInterval 15",
        "  ServerAliveCountMax 4",
        "  ConnectTimeout 15",
        "  LogLevel ERROR",
        "  LocalForward 127.0.0.1:%d %s:%d"
        % (config.tunnel_port if listen_port is None else listen_port,
           GUEST_CADDY_HOST, GUEST_CADDY_PORT),
        "",
    ]
    return "\n".join(lines)


def render_caddyfile(config):
    """Caddyfile входа: TLS на порту задания lab_ctl и проксирование в SSH-туннель.

    Basic-auth здесь не дублируется: пароль страницы проверяет Caddy ВМ задания. Заголовок Host
    сохраняется, поэтому страница, `/clickhouse/*`, `/airflow/*` и `/bi/*` работают теми же путями,
    что и внутри ВМ.
    """
    lines = [
        "# Сгенерировано lab/scripts/install_entry.py (#37 блок 2c). Не редактировать вручную.",
        "# Задание %s: внешний HTTPS-вход на lab_ctl (TLS тестового этапа, ADR-032)."
        % config.assignment_id,
        "{",
        "\tadmin off",
        "\tauto_https off",
        "}",
        "",
        ":%d {" % config.entry_port,
        "\ttls /etc/caddy/tls/%s /etc/caddy/tls/%s" % (TLS_CERT, TLS_KEY),
        "\treverse_proxy 127.0.0.1:%d {" % config.tunnel_port,
        "\t\t# запрос пришёл по HTTPS: сохранить схему для апстрима (Host не меняется)",
        "\t\theader_up X-Forwarded-Proto https",
        "\t}",
        "}",
        "",
    ]
    return "\n".join(lines)


def certificate_fingerprint(raw):
    """SHA-256 отпечаток сертификата (по DER) — открытое значение для сверки владельцем."""
    if len(raw) > MAX_CERT_BYTES or raw.count(PEM_BEGIN) != 1 or raw.count(PEM_END) != 1:
        raise EntryError("сертификат TLS должен быть одним PEM-блоком", step="tls")
    body = raw.split(PEM_BEGIN, 1)[1].split(PEM_END, 1)[0]
    try:
        der = base64.b64decode(b"".join(body.split()), validate=True)
    except (binascii.Error, ValueError):
        raise EntryError("сертификат TLS не декодируется как PEM", step="tls")
    if not der:
        raise EntryError("сертификат TLS пуст", step="tls")
    return "sha256:" + hashlib.sha256(der).hexdigest()


def _load_tls_material(config, prefix, uid):
    tls_dir = _dest(prefix, "%s/%s" % (config.entry_dir, TLS_DIR))
    cert_path = os.path.join(tls_dir, TLS_CERT)
    try:
        cert_info = os.lstat(cert_path)
    except OSError:
        raise EntryError("сертификат TLS не найден", step="tls")
    if stat.S_ISLNK(cert_info.st_mode) or not stat.S_ISREG(cert_info.st_mode):
        raise EntryError("сертификат TLS должен быть обычным файлом", step="tls")
    if cert_info.st_size > MAX_CERT_BYTES:
        raise EntryError("сертификат TLS больше предела", step="tls")
    try:
        with open(cert_path, "rb") as handle:
            cert_raw = handle.read(MAX_CERT_BYTES + 1)
    except OSError:
        raise EntryError("сертификат TLS не читается", step="tls")
    _read_private_file(os.path.join(tls_dir, TLS_KEY), "TLS-ключ входа", uid)
    return certificate_fingerprint(cert_raw)


def _read_unit(source_root, name):
    path = os.path.join(source_root, "lab", "deploy", name)
    try:
        info = os.lstat(path)
    except OSError:
        raise EntryError("юнит %s отсутствует в checkout" % name, step="units")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise EntryError("юнит %s в checkout не обычный файл" % name, step="units")
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def install(config_path, source_root, prefix="/", service_uid=None, service_gid=None):
    """Проверить state, отрендерить ssh/Caddy конфигурацию и поставить юниты; вернуть безопасный итог."""
    uid = os.geteuid() if service_uid is None else service_uid
    gid = os.getegid() if service_gid is None else service_gid
    config = load_entry_config(_dest(prefix, config_path), uid)
    try:
        endpoint = deliver_solution.load_assignment_endpoint(
            _dest(prefix, config.assignment_state), config.assignment_id, owner_uid=uid)
        deliver_solution.require_pinned_host_key(_dest(prefix, config.known_hosts), endpoint,
                                                 owner_uid=uid)
    except deliver_solution.DeliveryError as exc:
        raise EntryError(str(exc), step="assignment")
    if config.entry_host.lower() == endpoint.lower():
        # Адрес ВМ задания — не вход: ссылка на него не работает (сервис слушает на lab_ctl) и
        # раскрывает адрес гостя. Проверка ловит именно эту подмену.
        raise EntryError("публичный host входа совпадает с адресом ВМ задания: вход ссылается "
                         "на lab_ctl, а адрес гостя остаётся только в туннеле", step="assignment")
    _read_private_file(_dest(prefix, config.ssh_key), "ssh-ключ входа", uid)
    fingerprint = _load_tls_material(config, prefix, uid)

    entry_dir = _dest(prefix, config.entry_dir)
    _ensure_private_dir(_dest(prefix, ENTRY_ROOT), uid, gid)
    _ensure_private_dir(entry_dir, uid, gid)
    ssh_config_path = os.path.join(entry_dir, "ssh_config")
    caddyfile_path = os.path.join(entry_dir, "Caddyfile")
    _write_atomic(ssh_config_path, render_ssh_config(config, endpoint).encode("utf-8"),
                  PRIVATE_FILE_MODE, uid, gid)
    _write_atomic(caddyfile_path, render_caddyfile(config).encode("utf-8"), PRIVATE_FILE_MODE,
                  uid, gid)

    systemd_dir = _dest(prefix, SYSTEMD_ROOT)
    if not os.path.isdir(systemd_dir):
        raise EntryError("каталог systemd не найден", step="units")
    units_changed = []
    for name in UNIT_NAMES:
        target = os.path.join(systemd_dir, name)
        if _write_atomic(target, _read_unit(source_root, name).encode("utf-8"), CONFIG_MODE,
                         os.geteuid(), os.getegid()):
            units_changed.append(target)
    return {
        "status": "installed",
        "assignment_id": config.assignment_id,
        "entry_url": config.entry_url,
        "certificate": fingerprint,
        "rendered": [ssh_config_path, caddyfile_path],
        "units": [os.path.join(systemd_dir, name) for name in UNIT_NAMES],
        "units_changed": units_changed,
        "start": "systemctl enable --now %s@%s.service %s@%s.service"
        % (TUNNEL_UNIT.split("@")[0], config.assignment_id,
           ENTRY_UNIT.split("@")[0], config.assignment_id),
    }


def unit_instance_names(assignment_id):
    """Точные имена юнитов этого задания (без wildcard: они же идут в sudoers и в stop)."""
    return ("%s@%s.service" % (TUNNEL_UNIT.split("@")[0], assignment_id),
            "%s@%s.service" % (ENTRY_UNIT.split("@")[0], assignment_id))


def _run(command, label, step):
    """Один вызов с безопасным текстом отказа (метка и код, без stderr и сырых аргументов)."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=TIMEOUTS["systemctl"],
                                check=False)
    except (OSError, subprocess.SubprocessError):
        raise EntryError("%s не выполнен" % label, step=step)
    if result.returncode != 0:
        raise EntryError("%s завершился с кодом %d" % (label, result.returncode), step=step)
    return result


def _systemctl(arguments, step="start"):
    return _run([SYSTEMCTL] + list(arguments), "systemctl %s" % arguments[0], step)


def start_units(config):
    """`daemon-reload` (юниты только что записаны), затем включение и запуск обоих юнитов задания.

    Без `daemon-reload` systemd не видит свежеустановленные unit-файлы и `enable --now` работает по
    старому описанию: сначала перечитываем юниты, потом запускаем.
    """
    _systemctl(["daemon-reload"])
    _systemctl(["enable", "--now"] + list(unit_instance_names(config.assignment_id)))
    return {"status": "started", "assignment_id": config.assignment_id}


def start(config_path, prefix="/", service_uid=None):
    """Включить и запустить юниты входа (живое действие стенда: настоящие systemd, Docker и сеть)."""
    uid = os.geteuid() if service_uid is None else service_uid
    config = load_entry_config(_dest(prefix, config_path), uid)
    if prefix != "/":
        raise EntryError("запуск юнитов допустим только для настоящего systemd", step="start")
    return start_units(config)


def stop_units(config, via_sudo=None):
    """Закрыть вход задания: остановить ЕГО юниты туннеля и входа. Остановленный туннель
    закрывает и будущие forward-ы; candidate-доступ этим шагом не возвращается.

    root останавливает напрямую; пользователь платформы — только `sudo -n` ровно на эти два
    юнита (drop-in `neral-lab-stop-<id>`, ставит `install-stop-rights` от root). Никакого
    `disable`/`restart`/wildcard здесь нет: набор argv фиксирован."""
    names = list(unit_instance_names(config.assignment_id))
    if via_sudo is None:
        via_sudo = os.geteuid() != 0
    if via_sudo:
        _run([SUDO, "-n", SYSTEMCTL, "stop"] + names, "sudo systemctl stop", "stop")
    else:
        _systemctl(["stop"] + names, step="stop")
    return {"status": "stopped", "assignment_id": config.assignment_id}


def verify_absent(assignment_id, prefix="/"):
    """Доказать отсутствие входа задания read-only запросом systemd: юнитов обоих экземпляров
    нет (`LoadState=not-found`). Ошибка запроса и любой другой LoadState — не отсутствие, а
    отказ. Ни прав, ни изменений не нужно: `systemctl show` доступен и пользователю платформы."""
    if prefix != "/":
        raise EntryError("проверка отсутствия входа допустима только для настоящего systemd",
                         step="stop")
    for unit in unit_instance_names(assignment_id):
        result = _systemctl(["show", "-p", "LoadState", "--value", unit], step="stop")
        state = result.stdout.decode("utf-8", "replace").strip()
        if state != "not-found":
            raise EntryError("вход задания установлен (%s, LoadState=%s) — закройте его "
                             "--entry-config или уберите юниты" % (unit, state or "пусто"),
                             step="stop")
    return {"status": "absent_verified", "assignment_id": assignment_id}


def verify_closed(assignment_id, prefix="/"):
    """Доказать read-only, что candidate-вход задания закрыт СЕЙЧАС (просмотр экзаменатора
    открывается только при закрытом входе кандидата). Юнитов нет (`LoadState=not-found`)
    либо каждый остановлен (`ActiveState=inactive`): `stop` не делает `disable`, поэтому
    установленный вход мог снова подняться. Активный, неизвестный или нечитаемый статус,
    ошибка запроса и другой prefix — отказ, а не «вход закрыт».
    """
    if prefix != "/":
        raise EntryError("проверка закрытия входа допустима только для настоящего systemd",
                         step="stop")
    for unit in unit_instance_names(assignment_id):
        load = _systemctl(["show", "-p", "LoadState", "--value", unit], step="stop")
        loaded = load.stdout.decode("utf-8", "replace").strip()
        if loaded == "not-found":
            continue
        if loaded not in CLOSED_LOAD_STATES:      # masked не запускается; иное — нечитаемый статус
            raise EntryError(
                "статус candidate-входа задания не определён (%s, LoadState=%s): просмотр "
                "экзаменатора не открывается" % (unit, loaded or "пусто"), step="stop")
        active = _systemctl(["show", "-p", "ActiveState", "--value", unit], step="stop")
        state = active.stdout.decode("utf-8", "replace").strip()
        if state != "inactive":
            raise EntryError(
                "candidate-вход задания не закрыт (%s, ActiveState=%s): просмотр "
                "экзаменатора не открывается" % (unit, state or "пусто"), step="stop")
    return {"status": "closed", "assignment_id": assignment_id}


def stop_sudoers_line(assignment_id):
    """Ровно одна строка sudoers: только `systemctl stop` точных юнитов, без wildcard/SETENV."""
    return "lab ALL=(root) NOPASSWD: %s stop %s\n" % (
        SYSTEMCTL, " ".join(unit_instance_names(assignment_id)))


def _visudo_check(path):
    try:
        result = subprocess.run([VISUDO, "-cf", path], capture_output=True,
                                timeout=TIMEOUTS["systemctl"], check=False)
    except (OSError, subprocess.SubprocessError):
        raise EntryError("visudo не выполнен", step="sudoers")
    if result.returncode != 0:
        raise EntryError("sudoers не прошёл visudo -cf", step="sudoers")


def install_stop_rights(config_path, prefix="/", service_uid=None):
    """Root-owned drop-in `/etc/sudoers.d/neral-lab-stop-<id>` (0440): пользователь `lab` может
    остановить только эти два юнита. `visudo -cf` проверяет содержимое до публикации; чужой
    файл/dir не перезаписывается молча. Удаление — `rm` этого файла (описано в документации)."""
    uid = os.geteuid() if service_uid is None else service_uid
    config = load_entry_config(_dest(prefix, config_path), uid)
    directory = _dest(prefix, SUDOERS_DIR)
    try:
        info = os.lstat(directory)
    except OSError:
        raise EntryError("каталог sudoers не найден", step="sudoers")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise EntryError("каталог sudoers небезопасен (тип)", step="sudoers")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise EntryError("каталог sudoers небезопасен (владелец/права)", step="sudoers")
    target = os.path.join(directory, STOP_SUDOERS_PREFIX + config.assignment_id)
    temp = target + ".tmp.%d" % os.getpid()
    raw = stop_sudoers_line(config.assignment_id).encode("utf-8")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o440)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        _visudo_check(temp)
        os.replace(temp, target)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise EntryError("sudoers не установлен", step="sudoers")
    except EntryError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    os.chmod(target, 0o440)
    return {"status": "installed", "assignment_id": config.assignment_id,
            "sudoers": target, "commands": [SYSTEMCTL, "stop"] +
            list(unit_instance_names(config.assignment_id))}


def stop(config_path, prefix="/", service_uid=None, expected_assignment_id=None):
    """Остановить юниты входа задания (живое действие `lab_ctl`: настоящие systemd).

    `expected_assignment_id` — assignment текущего lifecycle: конфигурация входа обязана относиться
    к нему же. Несовпадение — отказ ДО `systemctl`/`sudo`, ни один чужой unit не останавливается."""
    uid = os.geteuid() if service_uid is None else service_uid
    config = load_entry_config(_dest(prefix, config_path), uid)
    if expected_assignment_id is not None and config.assignment_id != expected_assignment_id:
        raise EntryError("конфигурация входа относится к другому заданию (%s), а не %s: юниты не "
                         "останавливаются" % (config.assignment_id, expected_assignment_id),
                         step="stop")
    if prefix != "/":
        raise EntryError("остановка юнитов допустима только для настоящего systemd", step="stop")
    return stop_units(config)


def _service_ids():
    try:
        record = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        raise EntryError("на lab_ctl нет пользователя %s" % SERVICE_USER, step="config")
    return record.pw_uid, record.pw_gid


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="install_entry.py",
        description="Внешний HTTPS-вход задания на lab_ctl: рендер конфигурации и установка юнитов.")
    parser.add_argument("command", choices=("install", "stop", "install-stop-rights"),
                        help="install — установить вход задания; stop — закрыть его юниты; "
                             "install-stop-rights — root-owned sudoers drop-in на stop этих юнитов")
    parser.add_argument("--config", required=True,
                        help="private JSON входа (/var/lib/neral-lab/entry/<id>/entry.json, 0600)")
    parser.add_argument("--source-root", default=None,
                        help="корень checkout платформы (по умолчанию — корень этого репозитория)")
    parser.add_argument("--start", action="store_true",
                        help="сразу включить и запустить оба юнита (живое действие стенда)")
    args = parser.parse_args(argv)
    if args.command != "stop" and os.geteuid() != 0:
        print("отказ: установка входа, sudoers drop-in и остановка юнитов от root на lab_ctl",
              file=sys.stderr)
        return 2
    source_root = args.source_root or os.path.abspath(
        os.path.join(_SCRIPT_DIR, os.pardir, os.pardir))
    try:
        uid, gid = _service_ids()
        if args.command == "stop":
            result = stop(args.config, service_uid=uid)
        elif args.command == "install-stop-rights":
            result = install_stop_rights(args.config, service_uid=uid)
        else:
            result = install(args.config, source_root, service_uid=uid, service_gid=gid)
            if args.start:
                result = dict(result, **start(args.config, service_uid=uid))
    except EntryError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
