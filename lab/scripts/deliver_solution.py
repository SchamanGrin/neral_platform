#!/usr/bin/env python3
"""SSH-доставка проверенного снимка решения на уже подготовленную ВМ задания (neral_platform#11).

Команда получает снимок принятого точного SHA (`solution_snapshot.create_snapshot`), независимо
проверяет каталог снимка по его manifest/хешам и передаёт данные одним SSH-вызовом на stdin
доверенного receiver платформы. Код кандидата не исполняется ни локально, ни в Trusted-контуре:
передаются только байты файлов allowlist. Bootstrap/Docker/runtime/страница/прокси и запись
`deployed_sha` — следующие блоки C1; эта команда не является успешным деплоем задания.

Транспорт: endpoint — literal IPv4/IPv6 из защищённого JSON assignment-state (`public_ip`, `vm_id`;
кэш A3, живое перечитывание адреса добавляет orchestration-блок). Отдельные защищённые ssh-ключ и
known_hosts 0600; host key обязан быть заранее закреплён bootstrap, иначе явный отказ до запуска.
`ssh` идёт с `-F /dev/null`, `BatchMode=yes`, `StrictHostKeyChecking=yes`, `IdentitiesOnly=yes`,
`ForwardAgent=no`, своим `UserKnownHostsFile`/`GlobalKnownHostsFile` и без пользовательского
config; логин — фиксированный `ubuntu` или явно проверенный config. Удалённая команда — фиксированный
путь receiver без интерполяции данных задания; receiver запускается через `sudo -n`, потому что
release root принадлежит root (drop-in ставит `install_runtime.py`; точная строка без wildcard/лишних
аргументов, поэтому нестандартный `--ssh-user` без такого правила доставку не выполнит). Payload
уходит только в stdin; ключи, токены и cloud-конфиг в него не добавляются, дочернее окружение чистое.

Повторно снимок не строится: `deliver_prepared` принимает уже проверенный снимок
`fetch_solution.fetch_snapshot` и переиспользует ту же сверку manifest/файлов и тот же транспорт.
Тем же SSH-допуском `run_remote_deploy` вызывает фиксированный платформенный entrypoint ВМ
`lab_dispatch.py deploy` (активация release + обновление страницы задания): в stdin уходит только
документ assignment/SHA/явные компоненты/поля страницы, удалённая команда и пути не зависят от
данных задания, итог — проверенный structured ack.

Успех требует корректного structured ack receiver (`status`, assignment, SHA, число файлов, байты):
одного `exit 0` недостаточно. Сырой stdout/stderr гостя недоверенны и наружу не печатаются, только
безопасная классификация. Потерянный/испорченный ответ, обрыв соединения (код 255), timeout и
ненулевой код — явный отказ «состояние неизвестно»: release мог быть доставлен, повтор безопасен.
Весь SSH-вызов ограничен deadline и завершает свою process group; stdout/stderr читаются с пределом.
Удалённый receiver ограничен собственным deadline и убирает свой staging сам: остановка локального
ssh не доказывает удалённую очистку.
"""

import argparse
import errno
import hashlib
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import solution_snapshot  # noqa: E402  — принятая подготовка и сверка снимка точного SHA

ASSIGNMENT_RE = solution_snapshot.ASSIGNMENT_RE
SHA_RE = solution_snapshot.SHA_RE
NAME_RE = solution_snapshot.NAME_RE
SOLUTION_PATHS = solution_snapshot.SOLUTION_PATHS
MANIFEST_NAME = solution_snapshot.MANIFEST_NAME
PRIVATE_MODE = solution_snapshot.PRIVATE_MODE
FILE_MODE = solution_snapshot.FILE_MODE
MAX_FILES = solution_snapshot.MAX_FILES
MAX_FILE_BYTES = solution_snapshot.MAX_FILE_BYTES
MAX_TOTAL_BYTES = solution_snapshot.MAX_TOTAL_BYTES
MAX_MANIFEST_BYTES = solution_snapshot.MAX_TREE_LIST_BYTES

PLATFORM_LOGIN = "ubuntu"
LOGIN_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
KEY_FILE_MODE = 0o600
MAX_STATE_BYTES = 64 * 1024
MAX_KNOWN_HOSTS_BYTES = 1024 * 1024
SSH_TIMEOUT = 300
CONNECT_TIMEOUT = 10
# Тот же предел, что MAX_HEADER_BYTES receiver-а: 2000 коротких путей снимка обязаны помещаться.
MAX_WIRE_HEADER_BYTES = 4 * 1024 * 1024
READ_CHUNK = 64 * 1024
MAX_ACK_BYTES = 64 * 1024
MAX_STDERR_BYTES = 64 * 1024
REMOTE_PYTHON = "/usr/bin/python3"
REMOTE_RECEIVER = "/usr/local/lib/neral/receive_solution.py"
# receiver пишет release root 0700 root, поэтому запускается через sudo -n: drop-in
# install_runtime.py разрешает ровно эту команду с этими аргументами (без wildcard/SETENV,
# --release-root через sudo не разрешён). Это ограничение пути, а не снижение прав: A3 уже
# даёт логину ubuntu NOPASSWD: ALL.
REMOTE_SUDO = "/usr/bin/sudo"
REMOTE_COMMAND = "%s -n %s -I %s" % (REMOTE_SUDO, REMOTE_PYTHON, REMOTE_RECEIVER)
# Платформенный dispatcher активации на ВМ: тот же SSH-допуск и та же фиксированная политика, что у
# receiver-а. Отдельная строка sudoers разрешает ровно этот вызов с единственным аргументом `deploy`;
# путь входит в штатный manifest install_runtime.py и принадлежит root (0755), поэтому логин ubuntu
# не может подменить код, который выполняется от root.
REMOTE_DISPATCHER = "/opt/neral/lab/scripts/lab_dispatch.py"
REMOTE_DEPLOY_COMMAND = "%s -n %s -I %s deploy" % (REMOTE_SUDO, REMOTE_PYTHON, REMOTE_DISPATCHER)
DEPLOY_TIMEOUT = 1800
MAX_DEPLOY_PAYLOAD_BYTES = 1024 * 1024
MAX_DEPLOY_ACK_BYTES = 64 * 1024
DEPLOY_ACK_FIELDS = frozenset({"status", "assignment_id", "sha", "attempted_sha", "deployed_sha",
                          "step", "page"})
DEPLOY_ACK_STATUSES = ("deployed", "failed")
DEPLOY_PAGE_STATUSES = ("written", "failed")
HOST_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
                  "ecdsa-sha2-nistp521", "ssh-rsa")
UNKNOWN_STATE = ("release мог быть доставлен — состояние неизвестно, повтор безопасен, "
                 "deployed_sha не записан")
UNKNOWN_DEPLOY_STATE = ("активация могла выполниться — состояние неизвестно, повтор безопасен"
                       )


class DeliveryError(Exception):
    """Отказ доставки; текст безопасен для печати (без IP, ключей, сырого вывода гостя)."""


class _DeliveryTimeout(Exception):
    """Истёк общий deadline SSH-вызова."""


def _no_duplicates(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise DeliveryError("повторяющийся ключ в JSON")
        doc[key] = value
    return doc


def _read_private_file(path, label, max_bytes, owner_uid=None):
    """Прочитать защищённый обычный файл 0600 без symlink; иначе явный отказ.

    `owner_uid` — владелец, которому разрешено читать state (по умолчанию текущий uid). Отдельный
    uid нужен установщику входа на `lab_ctl`: он идёт от root, а state принадлежит пользователю
    `lab`, от которого работают юниты.
    """
    expected_uid = os.geteuid() if owner_uid is None else owner_uid
    try:
        info = os.lstat(path)
    except OSError:
        raise DeliveryError("%s не найден" % label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DeliveryError("%s должен быть обычным файлом, не symlink" % label)
    if info.st_uid != expected_uid:
        raise DeliveryError("%s принадлежит другому пользователю" % label)
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise DeliveryError("%s должен иметь права 0600" % label)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise DeliveryError("%s не читается" % label)
    try:
        opened = os.fstat(fd)
        if stat.S_ISLNK(opened.st_mode) or not stat.S_ISREG(opened.st_mode) or \
                opened.st_uid != expected_uid or stat.S_IMODE(opened.st_mode) != 0o600:
            raise DeliveryError("%s подменён во время чтения" % label)
        if opened.st_size > max_bytes:
            raise DeliveryError("%s больше предела" % label)
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            raise DeliveryError("%s больше предела" % label)
        return raw
    finally:
        os.close(fd)


def _require_private_file(path, label):
    """Проверить ключ, не читая его содержимое: 0600, наш uid, обычный файл, не symlink."""
    try:
        info = os.lstat(path)
    except OSError:
        raise DeliveryError("%s не найден" % label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DeliveryError("%s должен быть обычным файлом, не symlink" % label)
    if info.st_uid != os.geteuid():
        raise DeliveryError("%s принадлежит другому пользователю" % label)
    if stat.S_IMODE(info.st_mode) != KEY_FILE_MODE:
        raise DeliveryError("%s должен иметь права %04o" % (label, KEY_FILE_MODE))


def _validate_login(login):
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
        raise DeliveryError("неверный ssh-логин: ожидается простое имя пользователя")
    return login


def _validate_endpoint(value):
    """Endpoint — только literal IPv4/IPv6, не hostname и не ssh-опция."""
    if not isinstance(value, str):
        raise DeliveryError("в assignment-state нет literal endpoint")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise DeliveryError("endpoint из assignment-state не является literal IP")
    if getattr(address, "scope_id", None):
        raise DeliveryError("endpoint с scope id не принимается")
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise DeliveryError("endpoint из assignment-state недопустим")
    return str(address)


def load_assignment_endpoint(state_path, assignment_id, owner_uid=None):
    """Проверенный кэш A3 из защищённого JSON state: assignment/status/vm_id/public_ip."""
    raw = _read_private_file(state_path, "assignment-state", MAX_STATE_BYTES, owner_uid)
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise DeliveryError("assignment-state повреждён")
    if not isinstance(doc, dict):
        raise DeliveryError("assignment-state повреждён")
    if "assignment_id" in doc and doc["assignment_id"] != assignment_id:
        raise DeliveryError("assignment-state относится к другому заданию")
    if "status" in doc and doc["status"] != "ready":
        raise DeliveryError("assignment-state не в состоянии ready")
    vm_id = doc.get("vm_id")
    if not isinstance(vm_id, str) or not vm_id or len(vm_id) > 128:
        raise DeliveryError("в assignment-state нет vm_id")
    endpoint = _validate_endpoint(doc.get("public_ip"))
    return endpoint


def require_pinned_host_key(known_hosts_path, endpoint, owner_uid=None):
    """Host key должен быть закреплён bootstrap; нет pin — отказ до запуска ssh."""
    raw = _read_private_file(known_hosts_path, "known_hosts", MAX_KNOWN_HOSTS_BYTES, owner_uid)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DeliveryError("known_hosts повреждён")
    names = {endpoint, "[%s]:22" % endpoint}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if fields[0].startswith("@"):
            continue
        if len(fields) < 3 or fields[1] not in HOST_KEY_TYPES or not fields[2]:
            continue
        for host in fields[0].split(","):
            if host in names:
                return
    raise DeliveryError("host key задания не закреплён в known_hosts")


def build_ssh_command(ssh_binary, endpoint, login, key_path, known_hosts_path,
                      remote_command=REMOTE_COMMAND):
    """Фиксированная политика ssh: без пользовательского config, agent и remote-shell текста."""
    _validate_login(login)
    endpoint = _validate_endpoint(endpoint)
    return [
        ssh_binary,
        "-F", "/dev/null",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "ProxyCommand=none",
        "-o", "PermitLocalCommand=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "UserKnownHostsFile=%s" % known_hosts_path,
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "ConnectTimeout=%d" % CONNECT_TIMEOUT,
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", "LogLevel=ERROR",
        "-i", key_path,
        "-l", login,
        endpoint,
        remote_command,
    ]


def _check_relative_path(path):
    if not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/"):
        raise DeliveryError("недопустимый путь в снимке")
    parts = path.split("/")
    if len(parts) < 2:
        raise DeliveryError("путь вне поддерживаемых каталогов решения")
    for part in parts:
        if part in (".", "..") or part == ".git" or not NAME_RE.fullmatch(part):
            raise DeliveryError("опасное или неоднозначное имя пути в снимке")
    top = "/".join(parts[:2]) if parts[0] == "airflow" else parts[0]
    if top not in SOLUTION_PATHS:
        raise DeliveryError("путь вне allowlist решения")
    return path


def _load_manifest(snapshot_dir):
    path = os.path.join(snapshot_dir, MANIFEST_NAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise DeliveryError("в снимке нет manifest.json")
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        raise DeliveryError("manifest.json снимка не читается")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise DeliveryError("manifest.json снимка слишком большой")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise DeliveryError("manifest.json снимка повреждён")
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), list):
        raise DeliveryError("manifest.json снимка повреждён")
    return doc


def _scan_snapshot(root):
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        info = os.lstat(dirpath)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise DeliveryError("каталог снимка подменён")
        if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise DeliveryError("каталог снимка с неверными правами")
        for name in dirnames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise DeliveryError("symlink внутри снимка")
        for name in filenames:
            full = os.path.join(dirpath, name)
            file_info = os.lstat(full)
            if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
                raise DeliveryError("не обычный файл в снимке")
            if stat.S_IMODE(file_info.st_mode) != FILE_MODE:
                raise DeliveryError("файл снимка с неверными правами")
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            digest = hashlib.sha256()
            size = 0
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 16), b""):
                    digest.update(chunk)
                    size += len(chunk)
            found[rel] = (size, digest.hexdigest())
    return found


def _verified_snapshot(result, assignment_id, sha):
    """Проверить снимок после create_snapshot: manifest, файлы, права и allowlist."""
    destination = result.get("destination")
    if not isinstance(destination, str) or not destination:
        raise DeliveryError("create_snapshot не вернул каталог снимка")
    try:
        info = os.lstat(destination)
    except OSError:
        raise DeliveryError("каталог снимка исчез")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DeliveryError("каталог снимка подменён")
    doc = _load_manifest(destination)
    if doc.get("assignment_id") != assignment_id or doc.get("commit") != sha:
        raise DeliveryError("manifest.json снимка относится к другому заданию/SHA")
    if not isinstance(doc.get("total_files"), int) or isinstance(doc["total_files"], bool) or \
            not isinstance(doc.get("total_bytes"), int) or isinstance(doc["total_bytes"], bool):
        raise DeliveryError("manifest.json снимка повреждён")
    if len(doc["files"]) > MAX_FILES:
        raise DeliveryError("файлов в снимке больше предела")
    entries = []
    seen = set()
    total = 0
    for item in doc["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise DeliveryError("manifest.json снимка повреждён")
        path = _check_relative_path(item["path"])
        size = item["size"]
        digest = item["sha256"]
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_FILE_BYTES:
            raise DeliveryError("размер файла снимка недопустим")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise DeliveryError("sha256 файла снимка недопустим")
        key = path.casefold()
        if key in seen:
            raise DeliveryError("дубль или регистровая коллизия путей в снимке")
        seen.add(key)
        total += size
        entries.append((path, size, digest))
    if total > MAX_TOTAL_BYTES:
        raise DeliveryError("суммарный размер снимка больше предела")
    if doc["total_files"] != len(entries) or doc["total_bytes"] != total:
        raise DeliveryError("manifest.json снимка несогласован")
    expected = {path: (size, digest) for path, size, digest in entries}
    actual = _scan_snapshot(destination)
    actual.pop(MANIFEST_NAME, None)
    if actual != expected:
        raise DeliveryError("снимок повреждён или подменён: доставка отменена")
    entries.sort()
    return destination, entries, total


def _payload_header(assignment_id, sha, entries, total):
    doc = {
        "assignment_id": assignment_id,
        "commit": sha,
        "files": [{"path": path, "size": size, "sha256": digest}
                  for path, size, digest in entries],
        "total_bytes": total,
        "total_files": len(entries),
    }
    return (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8")


def _snapshot_payload(snapshot_dir, header, entries):
    """Header, затем байты файлов; при чтении повторно сверяются размер и sha256."""
    yield header
    for path, size, digest in entries:
        full = os.path.join(snapshot_dir, path)
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise DeliveryError("снимок изменился во время доставки")
            hasher = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = os.read(fd, min(READ_CHUNK, remaining))
                if not chunk:
                    raise DeliveryError("снимок изменился во время доставки")
                hasher.update(chunk)
                remaining -= len(chunk)
                yield chunk
            if os.read(fd, 1):
                raise DeliveryError("снимок изменился во время доставки")
            if hasher.hexdigest() != digest:
                raise DeliveryError("снимок изменился во время доставки")
        finally:
            os.close(fd)


def _clean_env():
    """Дочернее окружение без токенов, ключей облака и пользовательских SSH-переменных."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
    }


def _kill_group(proc):
    """Завершить всю свою process group (ssh и его потомки), собрать лидера."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _wait_bounded(proc, deadline):
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise _DeliveryTimeout()
        try:
            return proc.wait(timeout=min(0.1, left))
        except subprocess.TimeoutExpired:
            continue


def _close_stdin(proc):
    try:
        proc.stdin.close()
    except OSError:
        pass


def _parse_ack(raw, assignment_id, sha, file_count, total_bytes):
    if not raw.strip():
        raise DeliveryError("SSH завершился без подтверждения receiver; " + UNKNOWN_STATE)
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise DeliveryError("подтверждение receiver повреждено; " + UNKNOWN_STATE)
    except DeliveryError:
        raise DeliveryError("подтверждение receiver повреждено; " + UNKNOWN_STATE)
    if not isinstance(doc, dict) or set(doc) != {"status", "assignment_id", "sha", "files", "bytes"}:
        raise DeliveryError("подтверждение receiver не соответствует формату; " + UNKNOWN_STATE)
    if doc["status"] not in ("delivered", "reused"):
        raise DeliveryError("подтверждение receiver содержит неизвестный статус; " + UNKNOWN_STATE)
    if doc["assignment_id"] != assignment_id or doc["sha"] != sha:
        raise DeliveryError("подтверждение receiver относится к другому заданию/SHA; " + UNKNOWN_STATE)
    if not isinstance(doc["files"], int) or isinstance(doc["files"], bool) or \
            doc["files"] != file_count:
        raise DeliveryError("подтверждение receiver содержит неверное число файлов; " + UNKNOWN_STATE)
    if not isinstance(doc["bytes"], int) or isinstance(doc["bytes"], bool) or \
            doc["bytes"] != total_bytes:
        raise DeliveryError("подтверждение receiver содержит неверный объём; " + UNKNOWN_STATE)
    return doc


def _run_ssh(command, payload, timeout, unknown_state, max_out):
    """Запустить ssh, писать payload в stdin, ограниченно читать stdout; вернуть stdout.

    `unknown_state` — хвост сообщения об отказе: он различает «release мог быть доставлен» и
    «активация могла выполниться», поэтому текст ошибки передаёт вызывающий.
    """
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=_clean_env(), bufsize=0,
                                start_new_session=True)
    except OSError as exc:
        raise DeliveryError("SSH не запустился: %s" % (exc.strerror or exc.__class__.__name__))
    stdin_fd = proc.stdin.fileno()
    stdout_fd = proc.stdout.fileno()
    stderr_fd = proc.stderr.fileno()
    for fd in (stdin_fd, stdout_fd, stderr_fd):
        os.set_blocking(fd, False)
    deadline = time.monotonic() + timeout
    out = bytearray()
    stderr_total = 0
    pending = b""
    exhausted = False
    stdin_open = True
    out_done = err_done = False
    try:
        while not (out_done and err_done and not stdin_open):
            left = deadline - time.monotonic()
            if left <= 0:
                raise _DeliveryTimeout()
            read_fds = []
            if not out_done:
                read_fds.append(stdout_fd)
            if not err_done:
                read_fds.append(stderr_fd)
            write_fds = [stdin_fd] if stdin_open and (pending or not exhausted) else []
            ready_r, ready_w, _ = select.select(read_fds, write_fds, [], min(left, 0.5))
            if stdin_fd in ready_w:
                try:
                    if not pending and not exhausted:
                        try:
                            pending = next(payload)
                        except StopIteration:
                            exhausted = True
                    if pending:
                        written = os.write(stdin_fd, pending)
                        pending = pending[written:]
                    if exhausted and not pending:
                        _close_stdin(proc)
                        stdin_open = False
                except (BrokenPipeError, ConnectionResetError):
                    _close_stdin(proc)
                    stdin_open = False
                    pending = b""
                    exhausted = True
                except OSError as exc:
                    if exc.errno in (errno.EPIPE, errno.ECONNRESET):
                        _close_stdin(proc)
                        stdin_open = False
                        pending = b""
                        exhausted = True
                    else:
                        raise
            for fd in ready_r:
                try:
                    chunk = os.read(fd, READ_CHUNK)
                except BlockingIOError:
                    continue
                if fd == stdout_fd:
                    if not chunk:
                        out_done = True
                    else:
                        out.extend(chunk)
                        if len(out) > max_out:
                            raise DeliveryError("ответ удалённого процесса больше предела; "
                                                + unknown_state)
                else:
                    if not chunk:
                        err_done = True
                    else:
                        stderr_total += len(chunk)
                        if stderr_total > MAX_STDERR_BYTES:
                            # Содержимое гостя не печатается; дальше только опустошаем pipe.
                            stderr_total = MAX_STDERR_BYTES
            if not ready_r and not ready_w and (out_done or err_done):
                continue
        returncode = _wait_bounded(proc, deadline)
    except _DeliveryTimeout:
        _kill_group(proc)
        raise DeliveryError("SSH-вызов не завершился за %g с; %s" % (timeout, unknown_state))
    except BaseException:
        _kill_group(proc)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    if returncode != 0:
        if returncode == 255:
            # 255 — ошибка самого ssh, но удалённая операция могла уже выполниться до обрыва связи.
            raise DeliveryError("SSH: соединение, аутентификация или host key не подтверждены "
                                "(код 255); " + unknown_state)
        raise DeliveryError("удалённый вызов завершился с кодом %d; %s"
                            % (returncode, unknown_state))
    return bytes(out)


def deliver_snapshot(repo, assignment_id, sha, snapshot_parent, state_path, ssh_key,
                     known_hosts, login=PLATFORM_LOGIN, ssh_binary=None, timeout=SSH_TIMEOUT):
    """Подготовить и доставить снимок; вернуть безопасный результат без путей и адреса."""
    _validate_identity(assignment_id, sha)
    login = _validate_login(login)
    endpoint = load_assignment_endpoint(state_path, assignment_id)
    require_pinned_host_key(known_hosts, endpoint)
    _require_private_file(ssh_key, "ssh-ключ")
    ssh_binary = ssh_binary or shutil.which("ssh")
    if not ssh_binary:
        raise DeliveryError("системный ssh не найден")
    try:
        result = solution_snapshot.create_snapshot(repo, assignment_id, sha, snapshot_parent)
    except solution_snapshot.SnapshotError as exc:
        raise DeliveryError(str(exc))
    except OSError as exc:
        raise DeliveryError("сбой подготовки снимка: %s" % (exc.strerror or exc.__class__.__name__))
    return deliver_prepared(result, assignment_id, sha, state_path, ssh_key, known_hosts,
                            login=login, ssh_binary=ssh_binary, timeout=timeout,
                            endpoint=endpoint)


def deliver_prepared(result, assignment_id, sha, state_path, ssh_key, known_hosts,
                     login=PLATFORM_LOGIN, ssh_binary=None, timeout=SSH_TIMEOUT, endpoint=None):
    """Доставить уже подготовленный снимок (`fetch_solution.fetch_snapshot`) без второго git.

    Автодеплой получает снимок точного SHA от `fetch_solution.fetch_snapshot` и не должен делать
    второй mirror/clone: здесь тот же _verified_snapshot/_snapshot_payload/_run_ssh и та же политика
    host key, что у `deliver_snapshot`.
    """
    _validate_identity(assignment_id, sha)
    login = _validate_login(login)
    manifest = result.get("manifest") if isinstance(result, dict) else None
    if not isinstance(manifest, dict) or manifest.get("assignment_id") != assignment_id or \
            manifest.get("commit") != sha:
        raise DeliveryError("снимок относится к другому заданию/SHA: доставка отменена")
    endpoint = endpoint or load_assignment_endpoint(state_path, assignment_id)
    require_pinned_host_key(known_hosts, endpoint)
    _require_private_file(ssh_key, "ssh-ключ")
    ssh_binary = ssh_binary or shutil.which("ssh")
    if not ssh_binary:
        raise DeliveryError("системный ssh не найден")
    snapshot_dir, entries, total = _verified_snapshot(result, assignment_id, sha)
    header = _payload_header(assignment_id, sha, entries, total)
    if len(header) > MAX_WIRE_HEADER_BYTES:
        raise DeliveryError("заголовок payload больше предела receiver-а: доставка отменена до SSH")
    command = build_ssh_command(ssh_binary, endpoint, login, ssh_key, known_hosts)
    raw = _run_ssh(command, _snapshot_payload(snapshot_dir, header, entries), timeout,
                   UNKNOWN_STATE, MAX_ACK_BYTES)
    status = _parse_ack(raw, assignment_id, sha, len(entries), total)["status"]
    return {
        "assignment_id": assignment_id,
        "commit": sha,
        "files": len(entries),
        "bytes": total,
        "status": status,
        "snapshot_reused": bool(result.get("reused")),
    }


def _validate_identity(assignment_id, sha):
    if not isinstance(assignment_id, str) or not ASSIGNMENT_RE.fullmatch(assignment_id):
        raise DeliveryError("неверный assignment id: ожидается [A-Za-z0-9_-], 1-64 символа")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise DeliveryError("неверный sha: ожидается полный 40-hex commit SHA, не ветка/тег")


def _deploy_document(assignment_id, sha, components, page):
    """Документ dispatcher-а: только assignment/SHA/явные компоненты и поля страницы."""
    if not isinstance(components, (list, tuple)) or not components or \
            not all(isinstance(item, str) for item in components):
        raise DeliveryError("неверный явный список компонентов деплоя")
    if not isinstance(page, dict):
        raise DeliveryError("неверный документ страницы деплоя")
    return {
        "assignment_id": assignment_id,
        "sha": sha,
        "components": list(components),
        "page": page,
    }


def _parse_deploy_ack(raw, assignment_id, sha):
    """Проверить structured ack dispatcher-а; сырой текст гостя наружу не попадает."""
    if not raw.strip():
        raise DeliveryError("активация завершилась без подтверждения; " + UNKNOWN_DEPLOY_STATE)
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, DeliveryError):
        raise DeliveryError("подтверждение активации повреждено; " + UNKNOWN_DEPLOY_STATE)
    if not isinstance(doc, dict) or set(doc) != DEPLOY_ACK_FIELDS:
        raise DeliveryError("подтверждение активации не соответствует формату; "
                            + UNKNOWN_DEPLOY_STATE)
    if doc["status"] not in DEPLOY_ACK_STATUSES:
        raise DeliveryError("подтверждение активации содержит неизвестный статус; "
                            + UNKNOWN_DEPLOY_STATE)
    if doc["assignment_id"] != assignment_id or doc["sha"] != sha:
        raise DeliveryError("подтверждение активации относится к другому заданию/SHA; "
                            + UNKNOWN_DEPLOY_STATE)
    for field in ("attempted_sha", "deployed_sha"):
        value = doc[field]
        if value is not None and (not isinstance(value, str) or not SHA_RE.fullmatch(value)):
            raise DeliveryError("подтверждение активации содержит неверный SHA; "
                                + UNKNOWN_DEPLOY_STATE)
    if doc["attempted_sha"] != sha:
        raise DeliveryError("подтверждение активации относится к другой попытке; "
                            + UNKNOWN_DEPLOY_STATE)
    if not isinstance(doc["step"], str) or not doc["step"] or len(doc["step"]) > 64:
        raise DeliveryError("подтверждение активации содержит неверный шаг; "
                            + UNKNOWN_DEPLOY_STATE)
    if doc["page"] not in DEPLOY_PAGE_STATUSES:
        raise DeliveryError("подтверждение активации содержит неверный статус страницы; "
                            + UNKNOWN_DEPLOY_STATE)
    if doc["status"] == "deployed" and doc["deployed_sha"] != sha:
        raise DeliveryError("активация не подтвердила работающий SHA; " + UNKNOWN_DEPLOY_STATE)
    return doc


def run_remote_deploy(assignment_id, sha, components, page, state_path, ssh_key, known_hosts,
                      login=PLATFORM_LOGIN, ssh_binary=None, timeout=DEPLOY_TIMEOUT):
    """Вызвать фиксированный платформенный entrypoint ВМ (`lab_dispatch.py deploy`).

    Тот же SSH-допуск и та же политика host key, что у доставки: в stdin уходит только документ
    assignment/SHA/компоненты/страница, аргументы удалённой команды фиксированы (пути и коды — из
    trusted layout ВМ). Итог — проверенный structured ack, а не свободный текст гостя.
    """
    document = _deploy_document(assignment_id, sha, components, page)
    _validate_identity(assignment_id, sha)
    login = _validate_login(login)
    endpoint = load_assignment_endpoint(state_path, assignment_id)
    require_pinned_host_key(known_hosts, endpoint)
    _require_private_file(ssh_key, "ssh-ключ")
    ssh_binary = ssh_binary or shutil.which("ssh")
    if not ssh_binary:
        raise DeliveryError("системный ssh не найден")
    payload = (json.dumps(document, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(payload) > MAX_DEPLOY_PAYLOAD_BYTES:
        raise DeliveryError("документ активации больше предела: вызов отменён до SSH")
    command = build_ssh_command(ssh_binary, endpoint, login, ssh_key, known_hosts,
                                REMOTE_DEPLOY_COMMAND)
    raw = _run_ssh(command, iter([payload]), timeout, UNKNOWN_DEPLOY_STATE, MAX_DEPLOY_ACK_BYTES)
    return _parse_deploy_ack(raw, assignment_id, sha)


def _sigterm_to_exit(signum, _frame):
    raise SystemExit(128 + signum)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="deliver_solution.py",
        description="SSH-доставка проверенного снимка решения на подготовленную ВМ задания.")
    parser.add_argument("--repo", required=True, help="локальный bare/обычный Git mirror")
    parser.add_argument("--assignment-id", required=True, help="идентификатор задания")
    parser.add_argument("--sha", required=True, help="полный 40-hex commit SHA")
    parser.add_argument("--snapshot-parent", required=True,
                        help="защищённый каталог 0700 для снимков (вне репозитория)")
    parser.add_argument("--assignment-state", required=True,
                        help="защищённый JSON assignment-state с vm_id/public_ip")
    parser.add_argument("--ssh-key", required=True, help="закрытый ssh-ключ 0600")
    parser.add_argument("--known-hosts", required=True, help="отдельный known_hosts 0600 с pin")
    parser.add_argument("--ssh-user", default=PLATFORM_LOGIN,
                        help="ssh-логин (по умолчанию платформенный ubuntu)")
    args = parser.parse_args(argv)
    previous = signal.signal(signal.SIGTERM, _sigterm_to_exit)
    try:
        result = deliver_snapshot(args.repo, args.assignment_id, args.sha, args.snapshot_parent,
                                  args.assignment_state, args.ssh_key, args.known_hosts,
                                  login=args.ssh_user)
    except DeliveryError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
