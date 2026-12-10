#!/usr/bin/env python3
"""Идемпотентная установка платформенных файлов на подготовленную ВМ задания (C1, блок 4a).

Шаг bootstrap, а не готовый provision: команда раскладывает только платформенные файлы текущего
checkout (`lab/runtime`, `lab/gen`, `lab/scripts`) в фиксированные системные пути, создаёт
пустые state/release/bind-каталоги и sudoers drop-in для доставки. Пакеты, образы, docker,
генерация секретов, init/start, облако/TLS/прокси и код кандидата не затрагиваются — это
следующие блоки C1. Ничего не удаляется: существующие state/volume/release сохраняются,
содержимое state и bind-каталогов не читается и не переписывается.

Layout фиксирован и совпадает с ожиданиями принятых модулей: `lab.sh` ищет `gen/` рядом с
`runtime/`, `compose.yml` — относительные `caddy/`, `clickhouse/`, `bi/`, контекст сборки
образов — каталог `lab/`; receiver доставки — ровно `/usr/local/lib/neral/receive_solution.py`.
Поэтому устанавливаются `/opt/neral/lab/runtime`, `/opt/neral/lab/gen`,
`/opt/neral/lab/scripts` и `/usr/local/lib/neral`; плоско файлы не копируются.

Владельцы: платформенные каталоги 0700 root, скрипты 0755, конфиги 0644 root; release root
`/srv/lab/solutions` 0700 root (receiver под sudo пишет туда как root, activation читает как root);
state активации `/srv/lab/deploy-state` 0700 root; bind-каталоги `/srv/lab/work/{dags,dbt}` —
0755 владельцев контейнеров 50000:50000 / 10001:10001. Всё это — диапазон блока 4a.

Доставка и активация: `deliver_solution.py` вызывает receiver через `sudo -n` с точными
аргументами, а автодеплой — dispatcher активации `lab_dispatch.py deploy`. Drop-in
`/etc/sudoers.d/neral-receiver` содержит ровно две строки без wildcard/SETENV/добавочных
аргументов: receiver (`... -I /usr/local/lib/neral/receive_solution.py`, `--release-root` через
sudo не разрешён) и dispatcher (`... -I /opt/neral/lab/scripts/lab_dispatch.py deploy`). Перед
публикацией обязательно `visudo -cf` временного файла, затем атомарная замена; ошибка не
игнорируется. Оговорка об угрозе: A3 уже даёт
входу ubuntu `NOPASSWD: ALL`, поэтому этот drop-in не сужает существующие права и не является
снижением привилегий — он фиксирует намеренный путь доставки и сработает как ограничение, только
если общий NOPASSWD будет убран. Новых прав кандидату через SSH это не даёт: receiver валидирует
недоверенный payload и только пишет байты в release.

Идемпотентность: файлы сравниваются по содержимому и правам; совпавший файл не перезаписывается
(mtime сохраняется), изменённый заменяется атомарно. Ошибочный тип/symlink/владелец/права
назначения — явный отказ без chmod чужого объекта; верный владелец с неверным режимом (файл или
sudoers) тоже отказ до замены, содержимое такого файла сохраняется. Платформенные исходники
проверяются до первой мутации: только перечисленные в manifest обычные файлы доверенного checkout,
и проверяются все компоненты пути (открытие через `dir_fd`/`O_NOFOLLOW`): symlink в любом
компоненте, включая родительские каталоги самого `--source-root`, — отказ. Настоящие
Docker/SSH/облако/`/etc` здесь не требуются и не запускаются.

Запуск (root на уже подготовленной ВМ):
`python3 lab/scripts/install_runtime.py --source-root <checkout>`
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile

PRIVATE_MODE = 0o700
SCRIPT_MODE = 0o755
CONFIG_MODE = 0o644
SUDOERS_MODE = 0o440
WORK_DIR_MODE = 0o755
BIND_MODE = 0o755
MAX_SOURCE_BYTES = 8 * 1024 * 1024
READ_CHUNK = 64 * 1024
TIMEOUTS = {"visudo": 30}

PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

PLATFORM_ROOT = "/opt/neral"
RUNTIME_ROOT = "/opt/neral/lab/runtime"
GEN_ROOT = "/opt/neral/lab/gen"
SCRIPTS_ROOT = "/opt/neral/lab/scripts"
LIB_ROOT = "/usr/local/lib/neral"
RECEIVER_PATH = LIB_ROOT + "/receive_solution.py"
REMOTE_PYTHON = "/usr/bin/python3"
REMOTE_SUDO = "/usr/bin/sudo"
SUDOERS_PATH = "/etc/sudoers.d/neral-receiver"
SUDOERS_LOGIN = "ubuntu"
# Фиксированный путь dispatcher-а активации: его вызывает автодеплой (`deploy_assignment.py` →
# deliver_solution.run_remote_deploy) тем же SSH-допуском, что receiver.
DISPATCHER_PATH = SCRIPTS_ROOT + "/lab_dispatch.py"
RELEASE_ROOT = "/srv/lab/solutions"
DEPLOY_STATE_ROOT = "/srv/lab/deploy-state"
WORK_ROOT = "/srv/lab/work"
BIND_DIRS = {"dags": (WORK_ROOT + "/dags", 50000, 50000),
             "dbt": (WORK_ROOT + "/dbt", 10001, 10001)}
VISUDO_BINARY = "/usr/sbin/visudo"
VISUDO_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}

# платформенный layout: каталоги создаются только при отсутствии и только с этими правами
PLATFORM_DIRS = (PLATFORM_ROOT, PLATFORM_ROOT + "/lab", RUNTIME_ROOT, GEN_ROOT, SCRIPTS_ROOT,
                 LIB_ROOT)
PLATFORM_SRV_ROOT = "/srv/lab"

# Manifest платформенных исходных файлов: (путь в checkout, абсолютный путь установки, права).
# Только обычные файлы перечисленных каталогов: ни state/секретов, ни тестов, ни файлов
# кандидатского решения (выбор решения готовит снимок/доставка, не installer).
RUNTIME_FILES = (
    ("lab/runtime/lab.sh", RUNTIME_ROOT + "/lab.sh", SCRIPT_MODE),
    ("lab/runtime/compose.yml", RUNTIME_ROOT + "/compose.yml", CONFIG_MODE),
    ("lab/runtime/.env.example", RUNTIME_ROOT + "/.env.example", CONFIG_MODE),
    ("lab/runtime/caddy/Caddyfile", RUNTIME_ROOT + "/caddy/Caddyfile", CONFIG_MODE),
    ("lab/runtime/clickhouse/config.xml", RUNTIME_ROOT + "/clickhouse/config.xml", CONFIG_MODE),
    ("lab/runtime/clickhouse/users.xml", RUNTIME_ROOT + "/clickhouse/users.xml", CONFIG_MODE),
    ("lab/runtime/dbt/dbt_project.yml", RUNTIME_ROOT + "/dbt/dbt_project.yml", CONFIG_MODE),
    ("lab/runtime/dbt/profiles.yml", RUNTIME_ROOT + "/dbt/profiles.yml", CONFIG_MODE),
    ("lab/runtime/images/Dockerfile.dbt", RUNTIME_ROOT + "/images/Dockerfile.dbt", CONFIG_MODE),
    ("lab/runtime/images/Dockerfile.loader", RUNTIME_ROOT + "/images/Dockerfile.loader",
     CONFIG_MODE),
    ("lab/runtime/images/loader_entry.py", RUNTIME_ROOT + "/images/loader_entry.py", CONFIG_MODE),
    ("lab/runtime/bi/Dockerfile", RUNTIME_ROOT + "/bi/Dockerfile", CONFIG_MODE),
    ("lab/runtime/bi/build.sh", RUNTIME_ROOT + "/bi/build.sh", SCRIPT_MODE),
    ("lab/runtime/bi/requirements.txt", RUNTIME_ROOT + "/bi/requirements.txt", CONFIG_MODE),
    ("lab/runtime/bi/api/main.py", RUNTIME_ROOT + "/bi/api/main.py", CONFIG_MODE),
    ("lab/runtime/bi/build/tsconfig.json", RUNTIME_ROOT + "/bi/build/tsconfig.json",
     CONFIG_MODE),
    ("lab/runtime/bi/build/vite.config.mjs", RUNTIME_ROOT + "/bi/build/vite.config.mjs",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/index.html", RUNTIME_ROOT + "/bi/frontend/index.html",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/package.json", RUNTIME_ROOT + "/bi/frontend/package.json",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/package-lock.json",
     RUNTIME_ROOT + "/bi/frontend/package-lock.json", CONFIG_MODE),
    ("lab/runtime/bi/frontend/tsconfig.json", RUNTIME_ROOT + "/bi/frontend/tsconfig.json",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/vite.config.ts", RUNTIME_ROOT + "/bi/frontend/vite.config.ts",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/src/App.tsx", RUNTIME_ROOT + "/bi/frontend/src/App.tsx",
     CONFIG_MODE),
    ("lab/runtime/bi/frontend/src/main.tsx", RUNTIME_ROOT + "/bi/frontend/src/main.tsx",
     CONFIG_MODE),
)
# Все модули `lab/gen`, которые импортируются друг другом: `loader` импортирует `larch_valley`
# безусловно (выбор контракта по manifest.case), поэтому адаптер обязан стоять рядом и для retail.
GEN_FILES = tuple(("lab/gen/%s.py" % name, GEN_ROOT + "/%s.py" % name, CONFIG_MODE)
                  for name in ("generator", "larch_valley", "loader", "schema", "verify"))
SCRIPT_NAMES = ("activation_diagnostics", "activate_solution", "collect_diagnostics", "deliver_solution", "deploy_assignment", "fetch_solution",
                "gitea_api", "initialize_runtime", "install_runtime", "lab_dispatch",
                "receive_solution", "render_page", "setup_diagnostics", "solution_snapshot")
SCRIPT_FILES = tuple(("lab/scripts/%s.py" % name, SCRIPTS_ROOT + "/%s.py" % name, SCRIPT_MODE)
                     for name in SCRIPT_NAMES)
# фиксированный путь receiver из deliver_solution.REMOTE_RECEIVER — та же библиотека для sudo
RECEIVER_LIB_FILE = (("lab/scripts/receive_solution.py", RECEIVER_PATH, CONFIG_MODE),)
PLATFORM_FILES = RUNTIME_FILES + GEN_FILES + SCRIPT_FILES + RECEIVER_LIB_FILE


class InstallError(Exception):
    """Отказ установки; текст безопасен для печати (без содержимого state и адресов)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


def _sudoers_line(login=SUDOERS_LOGIN, python=REMOTE_PYTHON, receiver=RECEIVER_PATH):
    """Точная строка sudoers: фиксированный логин, команда, единственный аргумент -I."""
    for value in (login, python, receiver):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
            raise InstallError("недопустимый элемент строки sudoers")
    return "%s ALL=(root) NOPASSWD: %s -I %s\n" % (login, python, receiver)


def _dispatcher_sudoers_line(login=SUDOERS_LOGIN, python=REMOTE_PYTHON,
                             dispatcher=DISPATCHER_PATH):
    """Точная строка для активации: тот же логин/python, единственный аргумент `deploy`."""
    for value in (login, python, dispatcher):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
            raise InstallError("недопустимый элемент строки sudoers")
    return "%s ALL=(root) NOPASSWD: %s -I %s deploy\n" % (login, python, dispatcher)


SUDOERS_LINE = _sudoers_line()
DISPATCHER_SUDOERS_LINE = _dispatcher_sudoers_line()
# Один drop-in: доставка release и активация — две точные команды без wildcard/SETENV.
SUDOERS_CONTENT = SUDOERS_LINE + DISPATCHER_SUDOERS_LINE


def _lstat(path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def _dest(prefix, absolute):
    if prefix == "/":
        return os.path.normpath(absolute)
    return os.path.normpath(os.path.join(prefix, absolute.lstrip("/")))


def _require_dir(path, label, uid, mode=None, trusted=False):
    info = _lstat(path)
    if info is None:
        raise InstallError("%s не найден" % label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InstallError("%s должен быть каталогом, не symlink" % label)
    if info.st_uid != uid:
        raise InstallError("%s принадлежит другому пользователю" % label)
    if mode is not None and stat.S_IMODE(info.st_mode) != mode:
        raise InstallError("%s должен иметь права %04o" % (label, mode))
    if trusted and stat.S_IMODE(info.st_mode) & 0o022:
        raise InstallError("%s доступен на запись группе/другим" % label)
    return info


def _require_ancestors(prefix, path, uid):
    """Родительские каталоги до корня установки: root-owned и без записи группе/другим."""
    stop = os.path.normpath(prefix)
    current = os.path.dirname(os.path.normpath(path))
    while True:
        _require_dir(current, "родительский каталог платформенных файлов", uid, trusted=True)
        if current == stop:
            return
        parent = os.path.dirname(current)
        if parent == current:
            raise InstallError("путь установки вне выбранного корня")
        current = parent


def _fchown(fd, uid, gid):
    if (uid, gid) == (os.geteuid(), os.getegid()):
        return
    try:
        os.fchown(fd, uid, gid)
    except OSError:
        raise InstallError("не удалось выставить владельца платформенного каталога")


def _chown_path(path, uid, gid):
    if (uid, gid) == (os.geteuid(), os.getegid()):
        return
    try:
        os.chown(path, uid, gid)
    except OSError:
        raise InstallError("не удалось выставить владельца платформенного файла")


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_dir(prefix, absolute, uid, gid, mode, created):
    resolved = _dest(prefix, absolute)
    if os.path.lexists(resolved):
        _require_dir(resolved, "каталог %s" % absolute, uid, mode)
        return
    _require_ancestors(prefix, resolved, uid)
    try:
        os.mkdir(resolved, mode)
    except OSError:
        raise InstallError("не удалось создать каталог %s" % absolute)
    fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(fd, mode)
        _fchown(fd, uid, gid)
    finally:
        os.close(fd)
    created.append(absolute)


def _ensure_private_tree(prefix, absolute_dir, uid, gid, created):
    """Создать отсутствующие подкаталоги платформенного дерева как 0700 root."""
    resolved = _dest(prefix, absolute_dir)
    if os.path.lexists(resolved):
        _require_dir(resolved, "каталог %s" % absolute_dir, uid, PRIVATE_MODE)
        return
    parent_abs = os.path.dirname(os.path.normpath(absolute_dir))
    if not parent_abs or parent_abs == absolute_dir:
        raise InstallError("недопустимый путь каталога установки")
    parent = _dest(prefix, parent_abs)
    if not os.path.lexists(parent):
        _ensure_private_tree(prefix, parent_abs, uid, gid, created)
    _require_ancestors(prefix, resolved, uid)
    try:
        os.mkdir(resolved, PRIVATE_MODE)
    except OSError:
        raise InstallError("не удалось создать каталог %s" % absolute_dir)
    fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(fd, PRIVATE_MODE)
        _fchown(fd, uid, gid)
    finally:
        os.close(fd)
    created.append(absolute_dir)


def _ensure_bind_dir(prefix, absolute, platform_uid, owner_uid, owner_gid, created):
    resolved = _dest(prefix, absolute)
    if os.path.lexists(resolved):
        info = _require_dir(resolved, "рабочий bind-каталог %s" % absolute, owner_uid)
        if info.st_gid != owner_gid:
            raise InstallError("рабочий bind-каталог %s принадлежит другой группе" % absolute)
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise InstallError("рабочий bind-каталог %s доступен на запись группе/другим"
                               % absolute)
        return
    _require_ancestors(prefix, resolved, platform_uid)
    try:
        os.mkdir(resolved, BIND_MODE)
    except OSError:
        raise InstallError("не удалось создать рабочий bind-каталог %s" % absolute)
    fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(fd, BIND_MODE)
        _fchown(fd, owner_uid, owner_gid)
    finally:
        os.close(fd)
    created.append(absolute)


def _lstat_at(name, directory, label):
    """lstat одного компонента пути относительно открытого каталога, без следования symlink."""
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise InstallError("%s: компонент пути не проверяется" % label)


def _open_dir_at(name, directory, label):
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                       dir_fd=directory)
    except OSError:
        raise InstallError("%s: каталог пути не открывается" % label)


def _open_source_root(source_root):
    """Открыть корень bundle по компонентам от `/`: symlink в любом компоненте — отказ."""
    absolute = os.path.abspath(source_root)
    label = "путь исходного каталога bundle"
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in [item for item in absolute.split("/") if item]:
            info = _lstat_at(part, directory, label)
            if info is None:
                raise InstallError("исходный каталог платформенного bundle не найден")
            if stat.S_ISLNK(info.st_mode):
                raise InstallError("%s содержит symlink" % label)
            if not stat.S_ISDIR(info.st_mode):
                raise InstallError("%s содержит не каталог" % label)
            child = _open_dir_at(part, directory, label)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def _read_source(source_root, rel):
    """Прочитать обычный файл доверенного checkout; symlink в любом компоненте пути — отказ."""
    parts = rel.split("/")
    if not parts or any(not PART_RE.fullmatch(part) for part in parts):
        raise InstallError("недопустимый путь платформенного исходника: %s" % rel)
    directory = _open_source_root(source_root)
    fd = None
    try:
        for part in parts[:-1]:
            info = _lstat_at(part, directory, rel)
            if info is None:
                raise InstallError("в платформенном bundle нет обязательного файла %s" % rel)
            if stat.S_ISLNK(info.st_mode):
                raise InstallError("путь платформенного исходника %s проходит через symlink"
                                   % rel)
            if not stat.S_ISDIR(info.st_mode):
                raise InstallError("путь платформенного исходника %s содержит не каталог" % rel)
            child = _open_dir_at(part, directory, rel)
            os.close(directory)
            directory = child
        name = parts[-1]
        info = _lstat_at(name, directory, rel)
        if info is None:
            raise InstallError("в платформенном bundle нет обязательного файла %s" % rel)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InstallError("платформенный исходник %s должен быть обычным файлом, не symlink"
                               % rel)
        if info.st_size > MAX_SOURCE_BYTES:
            raise InstallError("платформенный исходник %s больше предела" % rel)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        except OSError:
            raise InstallError("платформенный исходник %s не читается" % rel)
    finally:
        os.close(directory)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_uid != info.st_uid or \
                opened.st_size != info.st_size:
            raise InstallError("платформенный исходник %s подменён во время чтения" % rel)
        chunks = []
        remaining = MAX_SOURCE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > MAX_SOURCE_BYTES:
            raise InstallError("платформенный исходник %s больше предела" % rel)
        return raw
    finally:
        os.close(fd)


def _read_installed(resolved, uid, gid, label):
    try:
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise InstallError("%s не читается" % label)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_gid != gid:
            raise InstallError("%s подменён или принадлежит другому пользователю" % label)
        chunks = []
        while True:
            chunk = os.read(fd, READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write(resolved, content, mode, uid, gid):
    directory = os.path.dirname(resolved)
    fd, temp = tempfile.mkstemp(prefix=".neral-install-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            _fchown(handle.fileno(), uid, gid)
            os.fsync(handle.fileno())
        os.replace(temp, resolved)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    _fsync_dir(directory)


def _install_file(prefix, absolute, content, mode, uid, gid, changed, unchanged):
    resolved = _dest(prefix, absolute)
    if os.path.lexists(resolved):
        info = _lstat(resolved)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InstallError("платформенный файл %s не является обычным файлом" % absolute)
        if info.st_uid != uid or info.st_gid != gid:
            raise InstallError("платформенный файл %s принадлежит другому пользователю"
                               % absolute)
        if stat.S_IMODE(info.st_mode) != mode:
            raise InstallError("платформенный файл %s имеет неверный режим (ожидается %04o)"
                               % (absolute, mode))
        if _read_installed(resolved, uid, gid, absolute) == content:
            unchanged.append(absolute)
            return
    _require_ancestors(prefix, resolved, uid)
    _atomic_write(resolved, content, mode, uid, gid)
    changed.append(absolute)


def _run_visudo(visudo, path, timeout):
    try:
        proc = subprocess.run([visudo, "-cf", path], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, env=dict(VISUDO_ENV))
    except (OSError, subprocess.SubprocessError):
        raise InstallError("проверка sudoers через visudo -cf не выполнена", step="sudoers")
    if proc.returncode != 0:
        raise InstallError("sudoers не прошёл проверку visudo -cf", step="sudoers")


def _publish_sudoers(prefix, uid, gid, visudo, timeouts):
    resolved = _dest(prefix, SUDOERS_PATH)
    directory = os.path.dirname(resolved)
    _require_ancestors(prefix, resolved, uid)
    fd, temp = tempfile.mkstemp(prefix=".neral-receiver-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(SUDOERS_CONTENT.encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        _run_visudo(visudo, temp, timeouts["visudo"])
        os.chmod(temp, SUDOERS_MODE)
        _chown_path(temp, uid, gid)
        os.replace(temp, resolved)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    _fsync_dir(directory)


def _install_sudoers(prefix, uid, gid, visudo, timeouts):
    resolved = _dest(prefix, SUDOERS_PATH)
    if os.path.lexists(resolved):
        info = _lstat(resolved)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InstallError("файл sudoers не является обычным файлом", step="sudoers")
        if info.st_uid != uid or info.st_gid != gid:
            raise InstallError("файл sudoers принадлежит другому пользователю", step="sudoers")
        if stat.S_IMODE(info.st_mode) != SUDOERS_MODE:
            raise InstallError("файл sudoers имеет неверный режим (ожидается %04o)"
                               % SUDOERS_MODE,
                               step="sudoers")
        if _read_installed(resolved, uid, gid, "файл sudoers") == \
                SUDOERS_CONTENT.encode("ascii"):
            return "unchanged"
    _publish_sudoers(prefix, uid, gid, visudo, timeouts)
    return "changed"


def _default_source_root():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(os.path.dirname(here))


def install(source_root=None, prefix="/", platform_uid=0, platform_gid=0, bind_owners=None,
            visudo=VISUDO_BINARY, timeouts=None):
    """Установить платформенные файлы; вернуть итог, при отказе — InstallError до/без частичных прав."""
    source_root = os.path.abspath(source_root or _default_source_root())
    timeouts = dict(TIMEOUTS, **(timeouts or {}))
    bind_owners = dict(bind_owners or {})
    owners = {component: tuple(bind_owners.get(component) or (uid, gid))
              for component, (_path, uid, gid) in BIND_DIRS.items()}

    info = _lstat(source_root)
    if info is None:
        raise InstallError("исходный каталог платформенного bundle не найден")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InstallError("исходный каталог bundle должен быть каталогом, не symlink")

    # все исходники читаются до первой мутации: отсутствие/подмена/symlink в пути — отказ без записи
    payload = [(absolute, mode, _read_source(source_root, rel))
               for rel, absolute, mode in PLATFORM_FILES]

    changed, unchanged, created = [], [], []
    for absolute in PLATFORM_DIRS:
        _ensure_dir(prefix, absolute, platform_uid, platform_gid, PRIVATE_MODE, created)
    _ensure_dir(prefix, PLATFORM_SRV_ROOT, platform_uid, platform_gid, PRIVATE_MODE, created)
    _ensure_dir(prefix, RELEASE_ROOT, platform_uid, platform_gid, PRIVATE_MODE, created)
    _ensure_dir(prefix, DEPLOY_STATE_ROOT, platform_uid, platform_gid, PRIVATE_MODE, created)
    _ensure_dir(prefix, WORK_ROOT, platform_uid, platform_gid, WORK_DIR_MODE, created)
    for component in ("dags", "dbt"):
        _ensure_bind_dir(prefix, BIND_DIRS[component][0], platform_uid,
                         owners[component][0], owners[component][1], created)
    for absolute, _mode, _content in payload:
        _ensure_private_tree(prefix, os.path.dirname(absolute), platform_uid, platform_gid,
                             created)
    for absolute, mode, content in payload:
        _install_file(prefix, absolute, content, mode, platform_uid, platform_gid,
                      changed, unchanged)
    sudoers = _install_sudoers(prefix, platform_uid, platform_gid, visudo, timeouts)
    return {
        "status": "installed" if changed or created or sudoers == "changed" else "unchanged",
        "changed": sorted(changed),
        "unchanged": sorted(unchanged),
        "created_dirs": sorted(created),
        "sudoers": sudoers,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="install_runtime.py",
        description="Идемпотентная установка платформенных файлов на подготовленной ВМ.")
    parser.add_argument("--source-root", default=None,
                        help="корень checkout платформы (по умолчанию — корень этого репозитория)")
    parser.add_argument("--visudo", default=VISUDO_BINARY,
                        help="системный visudo для проверки sudoers drop-in")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("отказ: установка платформенных файлов выполняется от root", file=sys.stderr)
        return 2
    try:
        result = install(source_root=args.source_root, visudo=args.visudo)
    except InstallError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
