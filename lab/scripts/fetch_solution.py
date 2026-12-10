#!/usr/bin/env python3
"""Получение точного commit задания из Gitea и подготовка снимка решения (neral_platform#11).

Команда `lab-ctl` получает объекты ровно одного commit приватного repo `assignments/<assignment_id>`
с фиксированного HTTPS remote Gitea в собственный временный bare mirror 0700 и передаёт его принятой
`solution_snapshot.create_snapshot`. Код кандидата не исполняется: нет checkout, submodules, LFS,
smudge, hooks и фильтров — читаются только объекты Git.

Конфигурация процесса — env и защищённые файлы (`GITEA_URL`, `GITEA_CA_FILE`, `GITEA_DEPLOY_USER`,
`GITEA_DEPLOY_TOKEN_FILE`). Токен не является аргументом CLI и не попадает в URL, argv, временные
файлы и вывод: пароль читает одноразовый askpass-скрипт из файла 0600 нашего uid; сам скрипт и mirror
удаляются и при успехе, и при отказе, и при прерывании (`finally`). Git запускается в отдельной
сессии, поэтому timeout/ошибка/отмена завершают всю свою process group, а не только лидера.
Git запускается с чистым окружением: не наследует `GIT_*`,
credential helpers, пользовательский и системный config; разрешён только https, redirects выключены,
TLS проверяется, lazy fetch запрещён. Наружу отдаётся только классификация ошибки без сырого stderr
(в нём бывают host/URL). Результат — commit/manifest/status без токена и URL.

Полученное недоверенно, поэтому диск ограничен простым Linux-средством: приём идёт одним pack
(`fetch.unpackLimit`/`transfer.unpackLimit` = 1: 0 этот Git не применяет и распаковывает объекты),
каждый дочерний git запускается под `prlimit` с hard-лимитом файла 64 МиБ (RLIMIT_FSIZE
наследуется всей группой, включая index-pack), а свой временный каталог ограничен soft-границами
128 МиБ и 4096 файлов, которые опрашиваются в течение всей работы git (включая время после
закрытия pipe) и перед снимком; ошибка обхода каталога — отказ, а не «размер 0». Это граница R&D,
не квота ФС: между опросами возможен overshoot, жёстко ограничен только отдельный файл.

Реальная Gitea и TLS — отдельная живая приёмка: локальные тесты подменяют только слой сети
(собственный локальный git origin) и fake git, поэтому не доказывают настоящую аутентификацию/TLS.
"""

import argparse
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
import tempfile
import time
import urllib.parse

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import gitea_api  # noqa: E402  — единое правило assignment id и layout repo задания
import solution_snapshot  # noqa: E402  — принятая материализация и сверка SHA

ASSIGNMENT_RE = gitea_api.ASSIGNMENT_RE
SHA_RE = gitea_api.SHA_RE
ORG = gitea_api.ORG

ENV_GITEA_URL = "GITEA_URL"
ENV_GITEA_CA_FILE = "GITEA_CA_FILE"
ENV_DEPLOY_USER = "GITEA_DEPLOY_USER"
ENV_TOKEN_FILE = "GITEA_DEPLOY_TOKEN_FILE"
# Имена для одноразового askpass-скрипта: он читает путь, а не значение токена.
ASKPASS_USER_ENV = "NERAL_GITEA_USER"
ASKPASS_TOKEN_ENV = "NERAL_GITEA_TOKEN_FILE"
ASKPASS_NAME = "askpass.sh"
# askpass-скрипт наш, кода из repo он не содержит; токен читается из защищённого файла.
ASKPASS_SCRIPT = """#!/bin/sh
# Одноразовый askpass текущей загрузки: имя — из окружения, пароль — из файла 0600.
case "$1" in
  [Uu]sername*) printf '%s' "$NERAL_GITEA_USER" ;;
  *) printf '%s' "$(cat -- "$NERAL_GITEA_TOKEN_FILE")" ;;
esac
"""
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")
TOKEN_FILE_MODE = 0o600
TOKEN_MAX_BYTES = 4096
WORKDIR_PREFIX = "neral-fetch-"
MIRROR_NAME = "mirror.git"
MIRROR_MODE = 0o700
TEMPLATE_NAME = "git-template"
# Границы недоверенного получения: hard RLIMIT_FSIZE каждого дочернего git и soft-границы
# своего временного каталога. Production-значения фиксированы; меньшие — только внутренний API.
HARD_FILE_LIMIT = 64 * 1024 * 1024
WORKDIR_TOTAL_LIMIT = 128 * 1024 * 1024
WORKDIR_FILE_LIMIT = 4096
LIMIT_POLL_INTERVAL = 0.1
PRLIMIT_NAME = "prlimit"
FSIZE_CHECK_TIMEOUT = 10
# Значения измерены на git 2.43: 0 сам Git не применяет (пак всё равно распаковывается), а при 1
# любой непустой fetch остаётся одним pack-файлом: число объектов никогда не меньше лимита.
PACK_UNPACK_LIMIT = 1
GIT_TIMEOUT = 120
READ_CHUNK = 64 * 1024
MAX_STDOUT_BYTES = 4096
MAX_STDERR_TAIL = 8192
# Классификация отказа git fetch: сырой stderr наружу не выводится, только категория.
_AUTH_MARKERS = (b"authentication failed", b"could not read username", b"could not read password",
                 b"invalid credentials", b"access denied", b"http 401", b"http 403",
                 b"the requested url returned error: 401", b"the requested url returned error: 403")
_MISSING_MARKERS = (b"not our ref", b"couldn't find remote ref", b"unadvertised object")
# index-pack обрывается и на hard-лимите файла (SIGXFSZ), и на настоящем повреждении pack.
_PACK_MARKERS = (b"invalid index-pack output", b"died of signal 25", b"file size limit exceeded",
                 b"file too large")
_NETWORK_MARKERS = (b"could not resolve host", b"unable to access", b"connection refused",
                    b"connection timed out", b"operation timed out", b"ssl certificate",
                    b"certificate verify failed", b"proxy")


class FetchError(Exception):
    """Отказ получения; текст безопасен для печати (без токена, URL и сырого stderr)."""


class _Timeout(Exception):
    """Истёк общий deadline дочернего git."""


class _LimitStop(Exception):
    """Получение останавливается границами своего workdir: превышение или невозможность проверки."""


class _WorkdirLimit(_LimitStop):
    """Свой временный каталог вышел за soft-границы: получение останавливается и убирается."""


class _LimitCheckFailed(_LimitStop):
    """Проверка soft-границ не удалась: получение без проверки не продолжается (fail-closed)."""


def _positive_int(name, value):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError("%s: ожидается положительное целое, найдено %r" % (name, value))
    return value


def _positive_float(name, value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not value > 0:
        raise ValueError("%s: ожидается положительное число, найдено %r" % (name, value))
    return float(value)


class FetchLimits:
    """Границы недоверенного получения (production-значения — константы модуля).

    `hard_file_bytes` — жёсткий RLIMIT_FSIZE каждого дочернего git: он наследуется потомками
    (index-pack, askpass) и не может быть поднят обратно. `total_bytes`/`max_files` — soft-границы
    своего временного каталога: проверяются опросом во время работы subprocess и перед снимком.
    Soft-границы не являются квотой файловой системы, между опросами возможен overshoot;
    жёстко ограничен только отдельный файл.
    """

    def __init__(self, hard_file_bytes=HARD_FILE_LIMIT, total_bytes=WORKDIR_TOTAL_LIMIT,
                 max_files=WORKDIR_FILE_LIMIT, poll_interval=LIMIT_POLL_INTERVAL):
        self.hard_file_bytes = _positive_int("hard_file_bytes", hard_file_bytes)
        self.total_bytes = _positive_int("total_bytes", total_bytes)
        self.max_files = _positive_int("max_files", max_files)
        self.poll_interval = _positive_float("poll_interval", poll_interval)


DEFAULT_LIMITS = FetchLimits()


class Transport:
    """Слой сети получения объектов.

    Production-путь всегда строит https-URL из проверенного assignment_id и разрешает git только
    https; тесты блока подменяют лишь этот слой собственным локальным git transport.
    """

    def __init__(self, url, allowed_protocols):
        scheme = urllib.parse.urlsplit(url).scheme
        allowed = [item for item in allowed_protocols.split(",") if item]
        if not scheme or scheme not in allowed:
            raise FetchError("транспорт получения не разрешён: %s" % (scheme or "нет схемы"))
        self.url = url
        self.allowed_protocols = ",".join(allowed)


class GiteaSource:
    """Проверенный источник: HTTPS base URL Gitea, CA, read-only пользователь и путь файла токена."""

    def __init__(self, base_url, user, token_file, ca_file=None):
        self.base_url = _validate_base_url(base_url)
        self.user = _validate_user(user)
        self.token_file = _validate_token_file(token_file)
        self.ca_file = _validate_ca_file(ca_file) if ca_file else None

    @classmethod
    def from_env(cls, environ=None):
        """Конфигурация процесса через env; значение токена в env не принимается."""
        environ = os.environ if environ is None else environ
        base_url = environ.get(ENV_GITEA_URL) or ""
        user = environ.get(ENV_DEPLOY_USER) or ""
        token_file = environ.get(ENV_TOKEN_FILE) or ""
        if not base_url:
            raise FetchError("%s не задан" % ENV_GITEA_URL)
        if not user:
            raise FetchError("%s не задан" % ENV_DEPLOY_USER)
        if not token_file:
            raise FetchError("%s не задан" % ENV_TOKEN_FILE)
        return cls(base_url, user, token_file, ca_file=environ.get(ENV_GITEA_CA_FILE) or None)


def _validate_base_url(base_url):
    """Голый https://host[:port] без path, userinfo, query и fragment; host без неоднозначностей."""
    if not isinstance(base_url, str) or any(c in base_url for c in "\r\n\t ") or not base_url:
        raise FetchError("%s не задан или содержит пробелы и управляющие символы" % ENV_GITEA_URL)
    try:
        parsed = urllib.parse.urlsplit(base_url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise FetchError("%s: ожидается https://host[:port] без path, userinfo, query и fragment"
                         % ENV_GITEA_URL) from None
    if (parsed.scheme != "https" or not host or (port is not None and not 1 <= port <= 65535)
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise FetchError("%s: ожидается https://host[:port] без path, userinfo, query и fragment"
                         % ENV_GITEA_URL)
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise FetchError("%s: неоднозначный host" % ENV_GITEA_URL) from None
        netloc = "[" + host + "]"
    elif HOST_RE.match(host):
        netloc = host
    else:
        raise FetchError("%s: неоднозначный host" % ENV_GITEA_URL)
    if port is not None:
        netloc += ":%d" % port
    return "https://" + netloc


def _validate_user(user):
    if not isinstance(user, str) or not USER_RE.match(user):
        raise FetchError("%s: ожидается имя пользователя Gitea [A-Za-z0-9._-], 1-40 символов"
                         % ENV_DEPLOY_USER)
    return user


def _validate_token_file(token_file):
    """Файл токена: обычный файл 0600 нашего uid, не symlink, ровно одна непустая строка."""
    if not isinstance(token_file, str) or not token_file:
        raise FetchError("%s не задан" % ENV_TOKEN_FILE)
    try:
        info = os.lstat(token_file)
    except OSError:
        raise FetchError("файл токена не найден: %s" % ENV_TOKEN_FILE) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise FetchError("файл токена должен быть обычным файлом, не symlink: %s" % ENV_TOKEN_FILE)
    if info.st_uid != os.geteuid():
        raise FetchError("файл токена принадлежит другому пользователю: %s" % ENV_TOKEN_FILE)
    if stat.S_IMODE(info.st_mode) != TOKEN_FILE_MODE:
        raise FetchError("файл токена должен иметь права %04o, найдено %04o: %s"
                         % (TOKEN_FILE_MODE, stat.S_IMODE(info.st_mode), ENV_TOKEN_FILE))
    if not 0 < info.st_size <= TOKEN_MAX_BYTES:
        raise FetchError("файл токена пуст или больше %d байт: %s" % (TOKEN_MAX_BYTES, ENV_TOKEN_FILE))
    try:
        fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise FetchError("файл токена не читается: %s" % ENV_TOKEN_FILE) from None
    try:
        raw = os.read(fd, TOKEN_MAX_BYTES + 1)
    except OSError:
        raise FetchError("файл токена не читается: %s" % ENV_TOKEN_FILE) from None
    finally:
        os.close(fd)
    body = raw[:-1] if raw.endswith(b"\n") else raw
    if len(raw) > TOKEN_MAX_BYTES or not body or any(b < 0x21 or b > 0x7E for b in body):
        raise FetchError("файл токена должен содержать одну строку без пробелов и управляющих "
                         "символов: %s" % ENV_TOKEN_FILE)
    return os.path.abspath(token_file)


def _validate_ca_file(ca_file):
    """CA — открытый сертификат: путь передаётся git через GIT_SSL_CAINFO, проверка TLS остаётся."""
    if not isinstance(ca_file, str) or not ca_file:
        raise FetchError("%s должен быть путём к файлу сертификата" % ENV_GITEA_CA_FILE)
    path = os.path.realpath(ca_file)
    if not os.path.isfile(path):
        raise FetchError("%s: файл сертификата не найден" % ENV_GITEA_CA_FILE)
    return path


def _repo_url(source, assignment_id):
    """URL repo задания строит программа из проверенного id; remote кандидата не принимается."""
    return source.base_url + "/" + ORG + "/" + urllib.parse.quote(assignment_id, safe="") + ".git"


def _https_transport(source, assignment_id):
    return Transport(_repo_url(source, assignment_id), "https")


def _git_binary():
    git = shutil.which("git")
    if not git:
        raise FetchError("системный git не найден")
    return git


def _git_options(mirror=None):
    """git без shell и без внешних credential helpers/redirects/отключения TLS."""
    options = [_git_binary(), "--no-replace-objects"]
    if mirror is not None:
        options += ["-C", mirror]
    return options + [
        "-c", "credential.helper=",
        "-c", "http.followRedirects=false",
        "-c", "http.sslVerify=true",
        "-c", "fetch.recurseSubmodules=false",
    ]


def _init_command(mirror, template):
    # Пустой template: никаких hooks и шаблонов в собственном mirror.
    return [_git_binary(), "--no-replace-objects", "init", "--bare", "-q",
            "--template=" + template, mirror]


def _fetch_command(mirror, transport, sha):
    """Приём всегда одним pack: иначе Git распаковывает мелкий fetch в россыпь loose objects."""
    return _git_options(mirror) + [
        "-c", "fetch.unpackLimit=%d" % PACK_UNPACK_LIMIT,
        "-c", "transfer.unpackLimit=%d" % PACK_UNPACK_LIMIT,
        "fetch", "--no-tags", "--depth=1", transport.url, sha,
    ]


def _type_command(mirror, sha):
    return _git_options(mirror) + ["cat-file", "-t", sha]


def _git_env(source, transport, home, askpass):
    """Чистое окружение git: без наследованных GIT_*, config и credential helpers."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.path.join(home, "gitconfig-absent"),
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": transport.allowed_protocols,
        "GIT_ASKPASS": askpass,
        ASKPASS_USER_ENV: source.user,
        ASKPASS_TOKEN_ENV: source.token_file,
    }
    if source.ca_file:
        env["GIT_SSL_CAINFO"] = source.ca_file
    return env


def _create_mirror(workdir):
    """Собственный bare mirror: каталог 0700 создаётся сам, права не зависят от umask процесса."""
    mirror = os.path.join(workdir, MIRROR_NAME)
    os.mkdir(mirror, MIRROR_MODE)
    return mirror


def _require_private_mirror(mirror):
    """Права mirror проверяются, а не предполагаются: umask пользователя их не понижает."""
    mode = stat.S_IMODE(os.lstat(mirror).st_mode)
    if mode != MIRROR_MODE:
        raise FetchError("mirror загрузки должен иметь права %04o, найдено %04o"
                         % (MIRROR_MODE, mode))


def _write_askpass(path):
    """Одноразовый askpass нашего uid: 0700, без symlink, токен читает из защищённого файла."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
    try:
        os.fchmod(fd, 0o700)
        view = memoryview(ASKPASS_SCRIPT.encode("utf-8"))
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    if stat.S_IMODE(os.lstat(path).st_mode) != 0o700:
        raise FetchError("не удалось выставить права 0700 одноразовому askpass-скрипту")
    return path


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Timeout()
    return left


def _prlimit_path():
    """Системный prlimit обязателен: без него hard-лимит файла не применяется и загрузка не идёт."""
    path = shutil.which(PRLIMIT_NAME)
    if not path:
        raise FetchError("системный %s не найден: hard-лимит файла дочернего git не применить"
                         % PRLIMIT_NAME)
    return path


def _limited_command(command, limits):
    """git запускается под prlimit: RLIMIT_FSIZE наследуется всей группой, включая index-pack."""
    return [_prlimit_path(), "--fsize=%d" % limits.hard_file_bytes, "--"] + list(command)


def _fsize_limit_applied(text, limits):
    """Вывод `prlimit --fsize` подтверждает, что soft и hard равны заданному лимиту."""
    expected = "%d" % limits.hard_file_bytes
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == "FSIZE":
            return fields[-3:-1] == [expected, expected]
    return False


def _scan_failed(root):
    """Отказ проверки без пути и текста OSError: в окружении бывают имена, наружу они не идут."""
    if root:
        return _LimitCheckFailed("временный каталог загрузки исчез или подменён при проверке "
                                 "границ: получение без проверки не выполняется")
    return _LimitCheckFailed("проверка границ временного каталога загрузки не удалась: "
                             "получение без проверки не выполняется")


def _check_workdir_limits(workdir, limits):
    """(байты, файлов) своего каталога или `_LimitStop`.

    Обход не открывает файлы и не следует symlink, поэтому спецфайл в каталоге проверку
    не подвешивает; обычные файлы считаются по lstat-размеру. Гонка с удалением уже
    перечисленного дочернего entry (git убрал свою запись) пропускается, а не превращается
    в отказ; любая другая ошибка обхода — явный отказ: непроверенный каталог не считается
    пустым. Исчезновение или подмена самого workdir тоже не успешная проверка.
    """
    total = files = 0
    stack = [(workdir, True)]
    while stack:
        path, root = stack.pop()
        try:
            with os.scandir(path) as scan:
                entries = list(scan)
        except FileNotFoundError:
            if root:
                raise _scan_failed(True) from None
            continue
        except OSError:
            raise _scan_failed(False) from None
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                raise _scan_failed(False) from None
            if stat.S_ISDIR(info.st_mode):
                stack.append((entry.path, False))
            elif stat.S_ISREG(info.st_mode):
                files += 1
                total += info.st_size
                if files > limits.max_files:
                    raise _WorkdirLimit("получение превысило soft-лимит числа файлов во временном "
                                        "каталоге (%d)" % limits.max_files)
                if total > limits.total_bytes:
                    raise _WorkdirLimit("получение превысило soft-лимит объёма временного каталога "
                                        "(%d МиБ)" % (limits.total_bytes // (1024 * 1024)))
    return total, files


def _kill_group(proc):
    """SIGKILL своей process group: git запускается лидером новой сессии, чужие не затрагиваются."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        if proc.poll() is None:
            proc.kill()


def _close_streams(proc):
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _terminate(proc):
    """Гарантированное завершение всей своей группы и сбор процесса, в том числе после ошибки.

    Лидер мог уже выйти, но его потомки (git-remote-https, index-pack, askpass) держат pipe и
    продолжают работу: группа добивается до сбора лидера, пока его pid ещё не переиспользован.
    Собранный (уже переиспользуемый) pid не сигналится: чужая группа не должна пострадать.
    """
    if proc.returncode is None:
        _kill_group(proc)
    _close_streams(proc)
    proc.wait()


def _wait_slice(deadline, next_check):
    """Ожидание процесса не длиннее интервала опроса и не выходит за общий deadline."""
    return max(min(_remaining(deadline), next_check - time.monotonic()), 0.0)


def _run_bounded(command, env, timeout, workdir, limits=None):
    """git в отдельной сессии с общим deadline под hard-лимитом файла и опросом soft-границ.

    Ожидание pipe никогда не дольше `poll_interval`, а после EOF обоих pipe процесс ждётся
    такими же короткими шагами с проверкой каталога, поэтому рост своего временного каталога
    проверяется всю работу subprocess: и при молчащем stdout, и при постоянном потоке stderr,
    и после закрытия pipe. Финальная проверка идёт и перед возвратом. Превышение границ или
    невозможность проверки завершает всю свою process group и убирает своё, как timeout и ошибка.
    """
    limits = limits or DEFAULT_LIMITS
    deadline = time.monotonic() + timeout
    next_check = time.monotonic()
    proc = subprocess.Popen(_limited_command(command, limits), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, bufsize=0,
                            start_new_session=True)
    stdout_fd, stderr_fd = proc.stdout.fileno(), proc.stderr.fileno()
    out, tail = bytearray(), bytearray()
    open_fds = {stdout_fd, stderr_fd}
    try:
        while open_fds:
            left = _remaining(deadline)
            now = time.monotonic()
            if now >= next_check:
                _check_workdir_limits(workdir, limits)
                next_check = now + limits.poll_interval
            ready, _, _ = select.select(list(open_fds), [], [],
                                        min(left, max(next_check - time.monotonic(), 0.0)))
            for ready_fd in ready:
                chunk = os.read(ready_fd, READ_CHUNK)
                if not chunk:
                    open_fds.discard(ready_fd)
                    continue
                if ready_fd == stdout_fd:
                    if len(out) < MAX_STDOUT_BYTES:
                        out += chunk[:MAX_STDOUT_BYTES - len(out)]
                else:
                    tail += chunk
                    if len(tail) > MAX_STDERR_TAIL:
                        tail[:] = tail[-MAX_STDERR_TAIL:]
        while True:
            try:
                returncode = proc.wait(timeout=_wait_slice(deadline, next_check))
            except subprocess.TimeoutExpired:
                _check_workdir_limits(workdir, limits)
                next_check = time.monotonic() + limits.poll_interval
                continue
            break
        # Финальная проверка: последний опрос мог быть до последних записей git.
        _check_workdir_limits(workdir, limits)
    except BaseException:
        # Timeout, ошибка чтения или отмена: убрать всю свою группу, а не только лидера.
        _terminate(proc)
        raise
    finally:
        _close_streams(proc)
    return returncode, bytes(out), bytes(tail)


def _run_git(label, command, env, timeout, workdir, limits=None):
    """(код, stdout, хвост stderr); хвост нужен только для классификации, наружу не выводится."""
    try:
        return _run_bounded(command, env, timeout, workdir, limits)
    except _Timeout:
        raise FetchError("%s не завершился за %g с" % (label, timeout)) from None
    except _LimitStop as exc:
        raise FetchError(str(exc)) from None
    except OSError as exc:
        raise FetchError("%s не запустился: %s" % (label, exc.strerror)) from None


def _verify_hard_file_limit(env, workdir, limits):
    """Проверить на месте, что prlimit реально применяет hard-лимит файла потомку.

    Явный отказ лучше загрузки без границы: без применения лимита не запускается ни один git.
    """
    prlimit = _prlimit_path()
    command = [prlimit, "--fsize=%d" % limits.hard_file_bytes, "--", prlimit, "--fsize"]
    try:
        returncode, out, _ = _run_bounded(command, env, FSIZE_CHECK_TIMEOUT, workdir, limits)
    except _Timeout:
        raise FetchError("проверка hard-лимита файла (prlimit) не завершилась за %g с"
                         % FSIZE_CHECK_TIMEOUT) from None
    except _LimitStop as exc:
        raise FetchError(str(exc)) from None
    except OSError as exc:
        raise FetchError("prlimit не запустился: %s" % exc.strerror) from None
    if returncode != 0 or not _fsize_limit_applied(out.decode("utf-8", "replace"), limits):
        raise FetchError("prlimit не применил hard-лимит файла %d байт: получение без границы "
                         "размера файла не выполняется" % limits.hard_file_bytes)


def _fetch_failure(tail, sha):
    """Классификация отказа git fetch без сырого stderr: в нём могут быть host/URL/секрет."""
    text = tail.lower()
    if any(marker in text for marker in _AUTH_MARKERS):
        return "git fetch: отказ доступа к repo задания (проверьте read-only пользователя и токен)"
    if any(marker in text for marker in _MISSING_MARKERS):
        return "git fetch: сервер не отдал точный объект %s" % sha
    if any(marker in text for marker in _PACK_MARKERS):
        return ("git fetch: полученный pack не принят (обрыв index-pack; возможное превышение "
                "hard-лимита размера файла)")
    if any(marker in text for marker in _NETWORK_MARKERS):
        return "git fetch: сетевая ошибка или ошибка TLS к Gitea"
    return "git fetch завершился отказом"


def _remove_workdir(path):
    """Удалить только свой временный каталог; значимая ошибка очистки не глотается."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "не удалось удалить временный каталог загрузки %s (%s)" % (
            path, exc.strerror or exc.__class__.__name__)
    return None


def _warn_cleanup_failure(message):
    """Сообщить о сбое очистки, когда исходное исключение уже уходит наружу, не подменяя его.

    Отмена (`KeyboardInterrupt`) и `SystemExit` сохраняют свой тип и код выхода: `SystemExit`
    с числовым кодом не печатает traceback, поэтому сообщение выводится сразу. Текст сообщения
    содержит только путь временного каталога и `strerror` — без токена, URL и сырого stderr.
    """
    try:
        print("предупреждение: %s" % message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        return


def _validate_inputs(assignment_id, sha):
    # fullmatch: `$` в шаблоне пропускал бы перевод строки внутри значения.
    if not isinstance(assignment_id, str) or not ASSIGNMENT_RE.fullmatch(assignment_id):
        raise FetchError("неверный assignment id: ожидается [A-Za-z0-9_-], 1-64 символа")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise FetchError("неверный sha: ожидается полный 40-hex commit SHA, не ветка/тег")


def _fetch_and_snapshot(source, transport, assignment_id, sha, output_parent, workdir, timeout,
                        limits=DEFAULT_LIMITS, submission=False):
    template = os.path.join(workdir, TEMPLATE_NAME)
    os.mkdir(template, 0o700)
    mirror = _create_mirror(workdir)
    askpass = _write_askpass(os.path.join(workdir, ASKPASS_NAME))
    env = _git_env(source, transport, workdir, askpass)
    _verify_hard_file_limit(env, workdir, limits)
    returncode, _, _ = _run_git("git init", _init_command(mirror, template), env, timeout, workdir,
                                limits)
    if returncode != 0:
        raise FetchError("git init завершился с кодом %d" % returncode)
    _require_private_mirror(mirror)
    returncode, _, tail = _run_git("git fetch", _fetch_command(mirror, transport, sha), env,
                                  timeout, workdir, limits)
    if returncode != 0:
        raise FetchError(_fetch_failure(tail, sha))
    returncode, out, _ = _run_git("git cat-file", _type_command(mirror, sha), env, timeout,
                                 workdir, limits)
    if returncode != 0:
        raise FetchError("объект %s отсутствует в полученном mirror" % sha)
    kind = out.decode("ascii", "replace").strip()
    if kind != "commit":
        raise FetchError("объект %s не является commit (тип: %s)" % (sha, kind or "нет"))
    # Soft-границы проверяются и перед снимком: после последнего опроса каталог мог вырасти.
    try:
        _check_workdir_limits(workdir, limits)
    except _LimitStop as exc:
        raise FetchError(str(exc)) from None
    try:
        if submission:
            result = solution_snapshot.create_submission_snapshot(
                mirror, assignment_id, sha, output_parent, git_timeout=timeout)
        else:
            result = solution_snapshot.create_snapshot(mirror, assignment_id, sha, output_parent,
                                                       git_timeout=timeout)
    except solution_snapshot.SnapshotError as exc:
        raise FetchError(str(exc)) from None
    return {
        "assignment_id": assignment_id,
        "commit": result["manifest"]["commit"],
        "destination": result["destination"],
        "manifest": result["manifest"],
        "reused": result["reused"],
        "status": "reused" if result["reused"] else "published",
    }


def fetch_snapshot(source, assignment_id, sha, output_parent, transport=None,
                   git_timeout=GIT_TIMEOUT, limits=None, submission=False):
    """Получить точный commit задания и подготовить снимок; повтор того же SHA безопасен.

    `limits` — границы недоверенного получения; production-вызов их не задаёт (DEFAULT_LIMITS).
    `transport` — только слой сети: production-вызов его не задаёт и всегда получает HTTPS к Gitea.
    Свой временный workdir удаляется в `finally`, поэтому очистка идёт и при KeyboardInterrupt, и
    при SIGTERM (через `main`), и при неожиданном исключении; отмена при этом не превращается в
    FetchError, а ошибка очистки не подменяет исходное исключение и не теряется: при отказе
    получения она добавляется в сообщение FetchError, при отмене и неожиданном исключении
    печатается предупреждение в stderr (тип исключения и код выхода не меняются).
    """
    _validate_inputs(assignment_id, sha)
    limits = limits or DEFAULT_LIMITS
    transport = transport or _https_transport(source, assignment_id)
    workdir = tempfile.mkdtemp(prefix=WORKDIR_PREFIX)
    result = error = cleanup_error = None
    try:
        result = _fetch_and_snapshot(source, transport, assignment_id, sha, output_parent,
                                     workdir, git_timeout, limits, submission)
    except FetchError as exc:
        error = exc
    except OSError as exc:
        error = FetchError("сбой временного каталога загрузки: %s"
                           % (exc.strerror or exc.__class__.__name__))
    finally:
        cleanup_error = _remove_workdir(workdir)
        if cleanup_error and error is None and result is None:
            # Отмена или неожиданное исключение уходит наружу как есть: сбой очистки добавляется
            # предупреждением, иначе он пропал бы вместе с разворачиванием стека.
            _warn_cleanup_failure(cleanup_error)
    if error is not None:
        if cleanup_error:
            raise FetchError("%s; %s" % (error, cleanup_error)) from None
        raise error
    if cleanup_error:
        raise FetchError("%s; снимок подготовлен: %s" % (cleanup_error, result["destination"]))
    return result


def _sigterm_to_exit(signum, _frame):
    """SIGTERM → SystemExit: `finally`-очистка workdir выполняется штатно, код выхода 128+15."""
    raise SystemExit(128 + signum)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="fetch_solution.py",
        description="Получение точного commit задания из Gitea и снимок решения "
                    "(airflow/dags, dbt, bi) на этот SHA.")
    parser.add_argument("--assignment-id", required=True, help="идентификатор задания")
    parser.add_argument("--sha", required=True, help="полный 40-hex commit SHA (не ветка/тег)")
    parser.add_argument("--output-parent", required=True,
                        help="защищённый каталог 0700 вне репозитория для снимков")
    args = parser.parse_args(argv)
    try:
        source = GiteaSource.from_env()
        previous = signal.signal(signal.SIGTERM, _sigterm_to_exit)
        try:
            result = fetch_snapshot(source, args.assignment_id, args.sha, args.output_parent)
        finally:
            signal.signal(signal.SIGTERM, previous)
    except FetchError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
