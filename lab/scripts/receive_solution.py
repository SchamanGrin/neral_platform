#!/usr/bin/env python3
"""Доверенный приём снимка решения на ВМ задания (neral_platform#11).

Платформенный процесс читает ровно один payload со stdin, проверяет его формат и хеши и
атомарно публикует каталог release в фиксированном корне (`/srv/lab/solutions` по умолчанию).
Ничего из payload не импортируется и не исполняется: файлы только пишутся байтами.

Формат payload — внутренний, без версии/совместимости: одна строка JSON-заголовка
(`assignment_id`, `commit`, `files[{path,size,sha256}]`, `total_bytes`, `total_files`) и сразу за
ней содержимое файлов в порядке заголовка. Заголовок ограничен 4 МиБ — как список дерева снимка,
поэтому 2000 коротких путей помещаются; число/размер файлов — пределами снимка. Пути проверяются
как относительные пути allowlist (`airflow/dags`, `dbt`, `bi`), traversal, symlink-имена, `.git`,
дубли и регистровые коллизии отвергаются до записи.

Весь приём ограничен собственным deadline (`RECEIVE_TIMEOUT`, 240 с для CLI): он прерывает и
ожидание заголовка, и чтение тела, и ожидание EOF, поэтому оборванный канал не удерживает процесс
и staging. Deadline меньше SSH-таймаута доставки (300 с) и задаётся только платформенной опцией
`main`, payload его не передаёт.

Публикация: staging-каталог 0700 внутри `<release-root>/<assignment_id>/`, файлы 0600, затем
`renameat2(RENAME_NOREPLACE)` на `<release-root>/<assignment_id>/<sha>`. Существующий release не
перезаписывается и не удаляется: совпавший с заголовком принимается как `reused`, иной — отказ.
Ошибка убирает только собственный staging; чужой каталог остаётся. Сбой уборки своего staging не
глотается: при отказе он добавляется в сообщение, при отмене печатается предупреждение, а успешный
ack не выдаётся, если staging не удалён. Успех подтверждается одной строкой JSON в stdout
(`status`, `assignment_id`, `sha`, `files`, `bytes`); сырые документы гостя наружу не печатаются.

Корень release создаёт bootstrap платформы (0700, владелец сервисного пользователя); сам receiver
его не создаёт. `--release-root` нужен только установке/локальным тестам: протокол доставки
корень не передаёт и кандидат его не задаёт. Настоящая ВМ, SSH и root здесь не проверяются.
"""

import argparse
import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile

ASSIGNMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SOLUTION_PATHS = ("airflow/dags", "dbt", "bi")
MANIFEST_NAME = "manifest.json"
STAGING_PREFIX = ".staging-"
RELEASE_ROOT = "/srv/lab/solutions"
MAX_FILES = 2000
MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_HEADER_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
RECEIVE_TIMEOUT = 240
READ_CHUNK = 64 * 1024
PRIVATE_MODE = 0o700
FILE_MODE = 0o600
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_LIBC = None


class ReceiveError(Exception):
    """Отказ приёма; текст безопасен для печати (без абсолютных путей окружения)."""


class _ReceiveTimeout(ReceiveError):
    """Истёк собственный deadline receiver-а."""


class Limits:
    """Пределы payload; production-вызов использует значения модуля."""

    def __init__(self, max_files=MAX_FILES, max_file_bytes=MAX_FILE_BYTES,
                 total_bytes=MAX_TOTAL_BYTES):
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.total_bytes = total_bytes


DEFAULT_LIMITS = Limits()


def _no_duplicates(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise ReceiveError("повторяющийся ключ в JSON payload")
        doc[key] = value
    return doc


def _manifest_bytes(header):
    return (json.dumps(header, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _check_relative_path(path):
    """Тот же allowlist, что у снимка: без traversal, symlink-имён и чужих верхних путей."""
    if not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/"):
        raise ReceiveError("недопустимый путь в payload")
    parts = path.split("/")
    if len(parts) < 2:
        raise ReceiveError("путь вне поддерживаемых каталогов решения")
    for part in parts:
        if part in (".", "..") or part == ".git" or not NAME_RE.fullmatch(part):
            raise ReceiveError("опасное или неоднозначное имя пути в payload")
    top = "/".join(parts[:2]) if parts[0] == "airflow" else parts[0]
    if top not in SOLUTION_PATHS:
        raise ReceiveError("путь вне allowlist решения")
    return path


def _read_header(stream, limits):
    line = stream.readline(MAX_HEADER_BYTES + 1)
    if len(line) > MAX_HEADER_BYTES:
        raise ReceiveError("заголовок payload больше предела")
    if not line.endswith(b"\n"):
        raise ReceiveError("payload не содержит заголовка")
    try:
        doc = json.loads(line.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise ReceiveError("заголовок payload повреждён")
    if not isinstance(doc, dict):
        raise ReceiveError("заголовок payload повреждён")
    expected_keys = {"assignment_id", "commit", "files", "total_bytes", "total_files"}
    if set(doc) != expected_keys:
        raise ReceiveError("заголовок payload не соответствует формату")
    if not isinstance(doc["assignment_id"], str) or \
            not ASSIGNMENT_RE.fullmatch(doc["assignment_id"]):
        raise ReceiveError("неверный assignment id в payload")
    if not isinstance(doc["commit"], str) or not SHA_RE.fullmatch(doc["commit"]):
        raise ReceiveError("неверный commit SHA в payload")
    if not isinstance(doc["files"], list):
        raise ReceiveError("заголовок payload повреждён")
    if len(doc["files"]) > limits.max_files:
        raise ReceiveError("файлов в payload больше предела")
    files = []
    seen = set()
    total = 0
    for item in doc["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ReceiveError("запись файла в payload повреждена")
        path = _check_relative_path(item["path"])
        size = item["size"]
        digest = item["sha256"]
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or \
                size > limits.max_file_bytes:
            raise ReceiveError("размер файла в payload недопустим")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ReceiveError("sha256 файла в payload недопустим")
        key = path.casefold()
        if key in seen:
            raise ReceiveError("дубль или регистровая коллизия путей в payload")
        seen.add(key)
        total += size
        files.append({"path": path, "size": size, "sha256": digest})
    if total > limits.total_bytes:
        raise ReceiveError("суммарный размер payload больше предела")
    if not isinstance(doc["total_bytes"], int) or isinstance(doc["total_bytes"], bool) or \
            doc["total_bytes"] != total:
        raise ReceiveError("total_bytes payload не совпадает с файлами")
    if not isinstance(doc["total_files"], int) or isinstance(doc["total_files"], bool) or \
            doc["total_files"] != len(files):
        raise ReceiveError("total_files payload не совпадает с файлами")
    doc["files"] = files
    return doc


def _expected(header):
    return {item["path"]: (item["size"], item["sha256"]) for item in header["files"]}


def _private_dir(path):
    """Существующий/созданный каталог ровно 0700 нашего uid, не symlink; иначе отказ."""
    if os.path.lexists(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReceiveError("ожидался каталог release, найден другой объект")
        if info.st_uid != os.geteuid():
            raise ReceiveError("каталог release принадлежит другому пользователю")
        if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise ReceiveError("каталог release имеет неверные права")
        return
    os.mkdir(path, PRIVATE_MODE)


def _require_release_root(release_root):
    try:
        info = os.lstat(release_root)
    except OSError:
        raise ReceiveError("корень release не подготовлен")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ReceiveError("корень release не является каталогом")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
        raise ReceiveError("корень release небезопасен (владелец/права)")


def _staging_dir(staging, directory):
    current = staging
    for part in directory.split("/"):
        current = os.path.join(current, part)
        if not os.path.lexists(current):
            os.mkdir(current, PRIVATE_MODE)
            continue
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReceiveError("каталог staging подменён")


def _write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


def _read_exact(stream, size, hasher, sink_fd=None):
    remaining = size
    while remaining:
        chunk = stream.read(min(READ_CHUNK, remaining))
        if not chunk:
            raise ReceiveError("payload оборван раньше объявленного размера")
        hasher.update(chunk)
        remaining -= len(chunk)
        if sink_fd is not None:
            view = memoryview(chunk)
            while view:
                view = view[os.write(sink_fd, view):]


def _receive_files(stream, staging, header):
    """Прочитать файлы payload; staging=None — только сверка хешей (повтор release)."""
    for item in header["files"]:
        hasher = hashlib.sha256()
        fd = None
        try:
            if staging is not None:
                _staging_dir(staging, os.path.dirname(item["path"]))
                target = os.path.join(staging, item["path"])
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                             os.O_CLOEXEC, FILE_MODE)
            _read_exact(stream, item["size"], hasher, fd)
            if hasher.hexdigest() != item["sha256"]:
                raise ReceiveError("sha256 файла не совпал с заголовком")
        finally:
            if fd is not None:
                os.close(fd)
    if stream.read(1):
        raise ReceiveError("лишние данные после payload")


def _scan_release(root):
    """Независимая сверка готового release: только 0700-каталоги/0600-обычные файлы."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        info = os.lstat(dirpath)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReceiveError("каталог release подменён")
        if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise ReceiveError("каталог release с неверными правами")
        for name in dirnames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise ReceiveError("symlink внутри release")
        for name in filenames:
            full = os.path.join(dirpath, name)
            file_info = os.lstat(full)
            if stat.S_ISLNK(file_info.st_mode):
                raise ReceiveError("symlink внутри release")
            if not stat.S_ISREG(file_info.st_mode):
                raise ReceiveError("не обычный файл в release")
            if stat.S_IMODE(file_info.st_mode) != FILE_MODE:
                raise ReceiveError("файл release с неверными правами")
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            digest = hashlib.sha256()
            size = 0
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 16), b""):
                    digest.update(chunk)
                    size += len(chunk)
            found[rel] = (size, digest.hexdigest())
    return found


def _load_manifest(release):
    path = os.path.join(release, MANIFEST_NAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise ReceiveError("в существующем release нет manifest.json")
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        raise ReceiveError("manifest.json существующего release не читается")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ReceiveError("manifest.json существующего release слишком большой")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise ReceiveError("manifest.json существующего release повреждён")
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), list):
        raise ReceiveError("manifest.json существующего release повреждён")
    return doc


def _verify_release(release, header, expected):
    info = os.lstat(release)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ReceiveError("существующий release не является каталогом")
    doc = _load_manifest(release)
    if doc.get("assignment_id") != header["assignment_id"] or \
            doc.get("commit") != header["commit"] or \
            doc.get("total_files") != header["total_files"] or \
            doc.get("total_bytes") != header["total_bytes"]:
        raise ReceiveError("существующий release относится к другому заданию/SHA")
    manifest = {}
    for item in doc["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ReceiveError("manifest.json существующего release повреждён")
        path = _check_relative_path(item["path"])
        if path in manifest:
            raise ReceiveError("manifest.json существующего release повреждён")
        manifest[path] = (item["size"], item["sha256"])
    if manifest != expected:
        raise ReceiveError("manifest.json существующего release не совпадает с payload")
    actual = _scan_release(release)
    actual.pop(MANIFEST_NAME, None)
    if actual != expected:
        raise ReceiveError("существующий release повреждён или подменён")


def _libc():
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def _publish_noreplace(staging, release):
    renameat2 = getattr(_libc(), "renameat2", None)
    if renameat2 is None:
        raise ReceiveError("публикация без перезаписи не поддерживается системой: нет renameat2")
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                          ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    if renameat2(_AT_FDCWD, os.fsencode(staging), _AT_FDCWD, os.fsencode(release),
                 _RENAME_NOREPLACE) == 0:
        return
    code = ctypes.get_errno()
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        raise FileExistsError(code, os.strerror(code), release)
    if code in (errno.ENOSYS, errno.EINVAL):
        raise ReceiveError("публикация без перезаписи не поддерживается системой: %s"
                           % os.strerror(code))
    raise ReceiveError("не удалось опубликовать release: %s" % os.strerror(code))


def _ack(status, header):
    return {
        "status": status,
        "assignment_id": header["assignment_id"],
        "sha": header["commit"],
        "files": header["total_files"],
        "bytes": header["total_bytes"],
    }


def _remove_staging(path):
    """Удалить только собственный staging; сбой очистки возвращается текстом, а не глотается.

    Наружу отдаётся только относительное имя staging-каталога и `strerror`: абсолютный путь
    содержит данные окружения и не печатается.
    """
    name = os.path.basename(path)
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "не удалось удалить собственный staging %s (%s)" % (
            name, exc.strerror or exc.__class__.__name__)
    return None


def _warn_cleanup_failure(message):
    """Сообщить о сбое очистки, когда исходное исключение уже уходит наружу, не подменяя его."""
    try:
        print("предупреждение: %s" % message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        return


def _receive_payload(stream, release_root, limits):
    """Прочитать payload и опубликовать release; cleanup и его сбой не скрываются."""
    header = _read_header(stream, limits)
    expected = _expected(header)
    assignment_dir = os.path.join(release_root, header["assignment_id"])
    release = os.path.join(assignment_dir, header["commit"])
    staging = None
    result = error = None
    try:
        _private_dir(assignment_dir)
        if os.path.lexists(release):
            _verify_release(release, header, expected)
            _receive_files(stream, None, header)
            result = _ack("reused", header)
        else:
            staging = tempfile.mkdtemp(dir=assignment_dir, prefix=STAGING_PREFIX)
            os.chmod(staging, PRIVATE_MODE)
            _receive_files(stream, staging, header)
            scanned = _scan_release(staging)
            if scanned != expected:
                raise ReceiveError("staging не совпал с payload: публикация отменена")
            _write_private(os.path.join(staging, MANIFEST_NAME), _manifest_bytes(header))
            try:
                _publish_noreplace(staging, release)
            except FileExistsError:
                # Параллельный приём успел опубликовать release: чужой каталог не перетираем,
                # принимаем только совпавший с этим payload. Свой staging ещё нужно убрать.
                _verify_release(release, header, expected)
                result = _ack("reused", header)
            else:
                staging = None
                result = _ack("delivered", header)
    except ReceiveError as exc:
        error = exc
    except OSError as exc:
        error = ReceiveError("сбой файловой системы приёма: %s"
                             % (exc.strerror or exc.__class__.__name__))
    finally:
        cleanup_error = _remove_staging(staging) if staging is not None else None
        if cleanup_error and error is None and result is None:
            # Отмена (`KeyboardInterrupt`, `SystemExit`) уходит наружу как есть: сбой очистки
            # добавляется предупреждением, иначе он пропал бы вместе с разворачиванием стека.
            _warn_cleanup_failure(cleanup_error)
    if error is not None:
        if cleanup_error:
            raise ReceiveError("%s; %s" % (error, cleanup_error)) from None
        raise error
    if cleanup_error:
        # Release уже мог быть опубликован, но подтверждать успех без уборки своего staging нельзя.
        raise ReceiveError(cleanup_error)
    return result


def receive_stream(stream, release_root=RELEASE_ROOT, limits=None, timeout=None):
    """Принять payload и опубликовать release; вернуть словарь structured ack.

    `timeout` — собственный deadline приёма (production CLI передаёт `RECEIVE_TIMEOUT`); он
    прерывает ожидание заголовка, тела и EOF. Малые значения передают только внутренние тесты,
    payload их не задаёт.
    """
    limits = limits or DEFAULT_LIMITS
    _require_release_root(release_root)
    if timeout is None:
        return _receive_payload(stream, release_root, limits)

    def expire(_signum, _frame):
        raise _ReceiveTimeout("приём не завершился за %g с: release мог быть опубликован, "
                              "повтор безопасен" % timeout)

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        return _receive_payload(stream, release_root, limits)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _sigterm_to_exit(signum, _frame):
    raise SystemExit(128 + signum)


def main(argv=None, timeout=RECEIVE_TIMEOUT):
    parser = argparse.ArgumentParser(
        prog="receive_solution.py",
        description="Приём снимка решения на ВМ задания из stdin и атомарная публикация release.")
    parser.add_argument("--release-root", default=RELEASE_ROOT,
                        help="корень release (по умолчанию платформенный /srv/lab/solutions)")
    args = parser.parse_args(argv)
    previous = signal.signal(signal.SIGTERM, _sigterm_to_exit)
    try:
        result = receive_stream(sys.stdin.buffer, args.release_root, timeout=timeout)
    except ReceiveError as exc:
        print("ошибка: %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("ошибка: сбой файловой системы приёма: %s"
              % (exc.strerror or exc.__class__.__name__), file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
