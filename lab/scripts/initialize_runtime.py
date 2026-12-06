#!/usr/bin/env python3
"""Подготовка УЖЕ установленного платформенного runtime на ВМ задания (C1, блок 4b).

Команда применяет готовые команды принятого runtime B2 (`lab/runtime/lab.sh`) к дереву, которое
разложил `install_runtime.py` (блок 4a), при УЖЕ загруженных образах:

  проверка установки и bind-каталогов → state полного вида → образы (`docker image inspect`)
  → `lab.sh init` (ТОЛЬКО первый раз) → bind-параметры решения в `state/base.env`
  → `lab.sh start` → `lab.sh health` → ОДНОкратная загрузка raw → `ready`

Это не provision ВМ и не установка Docker/образов: пакеты, `docker build`/`pull`, TLS/прокси/
страница задания, облако и код кандидата здесь не затрагиваются. Образы обязаны быть загружены
заранее (предзагрузка — отдельный блок C1); отсутствие образа — отказ ДО `init`/`start`, неявная
загрузка (`docker run`/`compose up` тянут отсутствующий образ) не запускается.

Порядок и повторы:
- `lab.sh init` создаёт `base.env`, `secret.env`, `page-password` и датасет seed 42. При частичном
  state сам `init` ПЕРЕСОЗДАЁТ оба env-файла (так задумано в B2 — иначе сервисы теряют доступ к
  данным в томах). Поэтому команда классифицирует state ДО вызова: полный state (все файлы, права
  0600, владелец, все обязательные ключи, непустой пароль страницы, датасет) — `init` не нужен;
  state отсутствует — `init` вызывается один раз; неполный/испорченный state — отказ БЕЗ
  пересоздания секретов (потерянный пароль и чужие права не «лечатся» молча).
- Bind-каталоги решения (`LAB_SOLUTION_DAGS` → `/srv/lab/work/dags`, `LAB_SOLUTION_DBT` →
  `/srv/lab/work/dbt`) дописываются в `state/base.env` после успешного `init` и ДО `start`, чтобы
  compose монтировал каталоги, созданные bootstrap, а не именованные тома. Значения env не
  интерполируются и не исполняются: файл разбирается как текст; уже заданное другое значение не
  перетирается (отказ).
- Повтор после успеха ничего не перегенерирует: `init` не вызывается, секреты остаются байт в
  байт, `start`/`health` идемпотентны, raw не перезагружается (данные рабочих таблиц кандидата и
  raw сохраняются). `lab.sh destroy`/`down -v` и смена секретов не вызываются никогда.
- Загрузка raw однократна: перед `lab.sh reset-raw --yes` пишется intent-файл, маркер `raw-loaded`
  — только после успешного загрузчика. Если intent есть, а маркера нет (обрыв, отмена, ошибка), то
  автоматического повтора НЕТ: raw мог изменить кандидат, слепой `reset-raw` уничтожил бы его
  работу. Такое состояние возвращается как `incomplete`, а осознанное решение оператора —
  `--reload-raw` (заменяет raw фиксированным набором seed 42). Опция ограничена ТОЛЬКО этим
  случаем: если маркер `raw-loaded` уже подтверждает загрузку, `--reload-raw` даёт явный отказ без
  `reset-raw` (общий reset — команда `lab.sh reset-raw --yes`). Маркеры проверяются как учётные
  файлы (обычный файл, наш uid, ровно 0600, ожидаемое содержимое): пустой/битый/чужой маркер —
  отказ, а не `done` и не `new`.

State подготовки — вне git, в `<state>/initialize/` (0700, файлы 0600, атомарная запись, flock на
всю подготовку, чтобы два запуска не смешивались): `.lock`, `raw-intent`, `raw-loaded`,
`state.json` (последний итог: статус, фаза, что сделано). Маркеры — это учёт шагов, а НЕ проверка
базы: готовность доказывает только `lab.sh health` (healthcheck контейнеров), состояние raw в
ClickHouse маркер не подтверждает. Отсутствием объекта считается ТОЛЬКО `FileNotFoundError`:
`PermissionError`/`EIO`/прочие ошибки проверки — отказ `blocked` до любых команд, а не `absent`
(новый `init`) и не `new` (повтор `reset-raw`).

Секреты: команда не печатает и не возвращает значения `state/*.env` и `page-password`; значения
читаются только для проверки полноты. Вывод подпроцессов не транслируется (сырые docker-логи не
выдаются): `lab.sh` сам пишет маскированный журнал в `<state>/lab.log`, туда и смотреть при
ошибке. Окружение подпроцессов минимальное (`PATH`, `LC_ALL`/`LANG`, `LAB_STATE` и проверенный
`LAB_LOADER_IMAGE`): унаследованные `LAB_*`/`COMPOSE_*`/`DOCKER_*`/`GIT_*`/токены не передаются.
Подпроцесс ограничен deadline и своей process group: группа завершается по `SIGKILL` и при
таймауте, и при любом исключении/`SIGTERM` (state — `unknown`, intent raw сохраняется).
Защищённый перенос секретов на `lab-ctl` эта команда не обещает — пока секреты только на
ВМ; это отдельный блок orchestration C1.

Запуск (root на ВМ, после `install_runtime.py`):
`python3 /opt/neral/lab/scripts/initialize_runtime.py [--reload-raw]`

Итог — JSON `{"status", "phase"/"init"/"bindings"/"raw", "detail"}` без значений env; коды выхода:
0 — `ready`; 2 — `blocked` (установка/state/образы/lock), 3 — `incomplete` (raw не подтверждён,
нужно решение `--reload-raw`), 4 — `failed` (команда runtime вернула ошибку), 5 — `unknown`
(таймаут/состояние определить нельзя).
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import install_runtime  # noqa: E402  — фиксированный layout/владельцы блока 4a

# layout установки (install_runtime) и права, которые команда проверяет у установленного дерева
RUNTIME_ROOT = install_runtime.RUNTIME_ROOT
GEN_ROOT = install_runtime.GEN_ROOT
WORK_ROOT = install_runtime.WORK_ROOT
BIND_DIRS = install_runtime.BIND_DIRS

STATE_FILE_MODE = 0o600
STATE_DIR_NAME = "state"
INIT_DIR_NAME = "initialize"
LOCK_NAME = ".lock"
STATE_RECORD = "state.json"
RAW_INTENT = "raw-intent"
RAW_LOADED = "raw-loaded"
STATE_FILES = ("base.env", "secret.env", "page-password")
DATASET_MANIFEST = os.path.join("dataset", "manifest.json")
MAX_STATE_BYTES = 64 * 1024
MAX_ENV_BYTES = 64 * 1024
READ_CHUNK = 64 * 1024
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Обязательные образы: те, что нужны `init` (одноразовый Caddy для bcrypt-хеша), `start` (сервисы
# default-профиля compose) и загрузке raw (образ загрузчика). Значения читаются из `.env.example`
# установленного runtime (первый запуск) или из `state/base.env` (там же можно закрепить digest).
REQUIRED_IMAGES = ("CLICKHOUSE_IMAGE", "POSTGRES_IMAGE", "AIRFLOW_IMAGE", "CADDY_IMAGE",
                   "BI_IMAGE", "LOADER_IMAGE")
# НЕ нужны этой команде: DBT_IMAGE — профиль `tools` (запускается только `lab.sh dbt`),
# BI_BUILDER_IMAGE — одноразовый builder `lab.sh bi-deploy`. Их отсутствие не мешает подготовке.
NOT_REQUIRED_IMAGES = ("DBT_IMAGE", "BI_BUILDER_IMAGE")
# Обязательные ключи state: без них runtime не работает (init пишет их все).
REQUIRED_SECRETS = ("POSTGRES_PASSWORD", "AIRFLOW_FERNET_KEY", "AIRFLOW_WEBSERVER_SECRET_KEY",
                    "AIRFLOW_USERNAME", "AIRFLOW_PASSWORD", "AIRFLOW_ROLE",
                    "CLICKHOUSE_CANDIDATE_PASSWORD", "CLICKHOUSE_LOADER_PASSWORD",
                    "LAB_BASIC_AUTH_USER", "LAB_BASIC_AUTH_HASH")
# Bind-каталоги решения в base.env: те же пути/владельцы, что создаёт bootstrap (install_runtime).
BINDINGS = (("LAB_SOLUTION_DAGS", "dags"), ("LAB_SOLUTION_DBT", "dbt"))
BINDINGS_HEADER = "# bind-каталоги решения (install_runtime, блок 4a)"
# Содержимое маркеров raw: UTC-отметка шага (см. `_write_atomic` ниже), не проверка базы.
RAW_INTENT_RE = re.compile(r"^started=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
RAW_LOADED_RE = re.compile(r"^loaded=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

TIMEOUTS = {"docker": 60, "init": 900, "start": 900, "health": 360, "raw": 900}
STATUSES = ("ready", "blocked", "incomplete", "failed", "unknown")
EXIT_CODES = {"ready": 0, "blocked": 2, "incomplete": 3, "failed": 4, "unknown": 5}


class PrepareError(Exception):
    """Отказ подготовки; текст безопасен для печати (без значений env и сырого вывода)."""

    def __init__(self, message, phase, status="blocked"):
        super().__init__(message)
        self.phase = phase
        self.status = status


class Cancelled(Exception):
    """Отмена по SIGTERM: подпроцессы своей группы завершаются, state — `unknown`."""


class _Phase:
    """Текущая фаза подготовки — чтобы отмена/обрыв записались с честной фазой."""

    def __init__(self):
        self.name = "validate"

    def set(self, name):
        self.name = name


# --- проверка установленного дерева ---


def _lstat(path, label, phase):
    """`lstat` объекта: `None` — объекта нет; любая иная ошибка проверки — отказ.

    Отсутствием считается ТОЛЬКО `FileNotFoundError`. `PermissionError`/`EIO`/прочие ошибки не
    должны выглядеть как «объекта нет»: иначе недоступный маркер raw читался бы как отсутствующий
    (`new`) и запуск повторил бы `reset-raw`, а недоступный state — как `absent` с новым `init`.
    Сообщение безопасно: ни `strerror`, ни путь не печатаются.
    """
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise PrepareError("не удалось проверить %s" % label, phase=phase)


def _installed(prefix, absolute):
    """Путь установленного объекта: `prefix` — только для temp-FS тестов, в production `/`."""
    if prefix == "/":
        return os.path.normpath(absolute)
    return os.path.normpath(os.path.join(prefix, absolute.lstrip("/")))


def _require_dir(path, uid, mode, label):
    info = _lstat(path, label, "validate")
    if info is None:
        raise PrepareError("%s не найден" % label, phase="validate")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PrepareError("%s должен быть каталогом, не symlink" % label, phase="validate")
    if info.st_uid != uid:
        raise PrepareError("%s принадлежит другому пользователю" % label, phase="validate")
    if mode is not None and stat.S_IMODE(info.st_mode) != mode:
        raise PrepareError("%s должен иметь права %04o" % (label, mode), phase="validate")
    return info


def _require_regular(path, uid, mode, label):
    info = _lstat(path, label, "validate")
    if info is None:
        raise PrepareError("%s не найден" % label, phase="validate")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PrepareError("%s должен быть обычным файлом, не symlink" % label, phase="validate")
    if info.st_uid != uid:
        raise PrepareError("%s принадлежит другому пользователю" % label, phase="validate")
    if stat.S_IMODE(info.st_mode) != mode:
        raise PrepareError("%s должен иметь права %04o" % (label, mode), phase="validate")


def _check_installation(prefix, platform_uid, runtime_root, lab_sh, owners):
    """Проверить установленное дерево (install_runtime) и bind-каталоги до любых изменений."""
    _require_dir(runtime_root, platform_uid, install_runtime.PRIVATE_MODE,
                 "каталог установленного runtime")
    _require_dir(_installed(prefix, GEN_ROOT), platform_uid, install_runtime.PRIVATE_MODE,
                 "каталог lab/gen рядом с runtime")
    _require_regular(lab_sh, platform_uid, install_runtime.SCRIPT_MODE,
                     "lab.sh установленного runtime")
    for name in (".env.example", "compose.yml"):
        _require_regular(os.path.join(runtime_root, name), platform_uid,
                         install_runtime.CONFIG_MODE, "файл %s установленного runtime" % name)
    _require_dir(_installed(prefix, WORK_ROOT), platform_uid, install_runtime.WORK_DIR_MODE,
                 "каталог %s" % WORK_ROOT)
    for component, (path, _uid, _gid) in BIND_DIRS.items():
        uid, gid = owners[component]
        info = _require_dir(_installed(prefix, path), uid, None, "bind-каталог %s" % path)
        if info.st_gid != gid:
            raise PrepareError("bind-каталог %s принадлежит другой группе" % path,
                               phase="validate")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise PrepareError("bind-каталог %s доступен на запись группе/другим" % path,
                               phase="validate")


# --- state runtime: полный / отсутствующий / неполный ---


def _read_regular_bytes(path, label, limit, phase):
    """Прочитать байты обычного файла без следования symlink (предел размера)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise PrepareError("%s не читается" % label, phase=phase)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise PrepareError("%s не обычный файл" % label, phase=phase)
        if opened.st_size > limit:
            raise PrepareError("%s больше предела" % label, phase=phase)
        chunks, remaining = [], limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_state_bytes(path, label, limit=MAX_STATE_BYTES):
    """Прочитать файл state: обычный файл 0600 нашего uid, не symlink, не больше предела."""
    info = _lstat(path, label, "state")
    if info is None:
        raise PrepareError("%s отсутствует" % label, phase="state")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PrepareError("%s должен быть обычным файлом, не symlink" % label, phase="state")
    if info.st_uid != os.geteuid():
        raise PrepareError("%s принадлежит другому пользователю" % label, phase="state")
    if stat.S_IMODE(info.st_mode) != STATE_FILE_MODE:
        raise PrepareError("%s должен иметь права %04o" % (label, STATE_FILE_MODE),
                           phase="state")
    return _read_regular_bytes(path, label, limit, "state")


def _parse_env(raw, label):
    """Разобрать dotenv-текст в dict. Значения НЕ интерполируются и не исполняются."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PrepareError("%s не читается как UTF-8" % label, phase="state")
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not ENV_KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def _state_file_problems(state_dir):
    """Причины, по которым state нельзя считать полным (без значений: только имена и права)."""
    problems = []
    for name in STATE_FILES:
        info = _lstat(os.path.join(state_dir, name), "state/%s" % name, "state")
        if info is None:
            problems.append("нет %s" % name)
        elif stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            problems.append("%s не обычный файл" % name)
        elif info.st_uid != os.geteuid():
            problems.append("%s принадлежит другому пользователю" % name)
        elif stat.S_IMODE(info.st_mode) != STATE_FILE_MODE:
            problems.append("у %s неверные права (ожидается %04o)" % (name, STATE_FILE_MODE))
    dataset = os.path.join(state_dir, DATASET_MANIFEST)
    info = _lstat(dataset, "state/%s" % DATASET_MANIFEST, "state")
    if info is None:
        problems.append("нет датасета (dataset/manifest.json)")
    elif stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        problems.append("dataset/manifest.json не обычный файл")
    if problems:
        return problems
    base = _parse_env(_read_state_bytes(os.path.join(state_dir, "base.env"), "state/base.env"),
                      "state/base.env")
    absent = [key for key in REQUIRED_IMAGES if not base.get(key)]
    if absent:
        problems.append("в base.env нет значений образов: %s" % ", ".join(absent))
    secrets = _parse_env(
        _read_state_bytes(os.path.join(state_dir, "secret.env"), "state/secret.env"),
        "state/secret.env")
    absent = [key for key in REQUIRED_SECRETS if not secrets.get(key)]
    if absent:
        problems.append("в secret.env нет значений: %s" % ", ".join(absent))
    if not _read_state_bytes(os.path.join(state_dir, "page-password"),
                             "state/page-password").strip():
        problems.append("пустой page-password")
    return problems


def _classify_state(state_dir):
    """`absent` — state не создан; `full` — рабочий; `partial` — есть, но не работоспособен."""
    info = _lstat(state_dir, "каталог state", "state")
    if info is None:
        return "absent"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PrepareError("каталог state должен быть каталогом, не symlink", phase="state")
    if info.st_uid != os.geteuid():
        raise PrepareError("каталог state принадлежит другому пользователю", phase="state")
    if stat.S_IMODE(info.st_mode) != install_runtime.PRIVATE_MODE:
        raise PrepareError("у каталога state должны быть права %04o"
                           % install_runtime.PRIVATE_MODE, phase="state")
    if not any(_lstat(os.path.join(state_dir, name), "state/%s" % name, "state") is not None
               for name in STATE_FILES + (DATASET_MANIFEST,)):
        return "absent"
    if _state_file_problems(state_dir):
        return "partial"
    return "full"


# --- запись state подготовки ---


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path, data):
    """Атомарно записать файл state 0600 нашего uid (temp в том же каталоге, fsync, rename)."""
    directory = os.path.dirname(path)
    try:
        fd, temp = tempfile.mkstemp(prefix=".initialize-", dir=directory)
    except OSError:
        raise PrepareError("не удалось создать файл state в %s" % directory, phase="state")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), STATE_FILE_MODE)
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    _fsync_dir(directory)


def _ensure_private_dir(path, label):
    info = _lstat(path, label, "state")
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise PrepareError("%s должен быть каталогом, не symlink" % label, phase="state")
        if info.st_uid != os.geteuid():
            raise PrepareError("%s принадлежит другому пользователю" % label, phase="state")
        if stat.S_IMODE(info.st_mode) != install_runtime.PRIVATE_MODE:
            raise PrepareError("%s должен иметь права %04o"
                               % (label, install_runtime.PRIVATE_MODE), phase="state")
        return
    try:
        os.mkdir(path, install_runtime.PRIVATE_MODE)
        os.chmod(path, install_runtime.PRIVATE_MODE)
    except OSError:
        raise PrepareError("не удалось создать каталог %s" % label, phase="state")


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _record(work_dir, **fields):
    """Записать текущий итог подготовки (`state.json`) — без значений env."""
    document = {"updated": _utc_now()}
    document.update(fields)
    _write_atomic(os.path.join(work_dir, STATE_RECORD),
                  (json.dumps(document, ensure_ascii=False, sort_keys=True) + "\n").encode())


# --- подпроцессы ---


def _kill_group(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


def _run(argv, env, timeout, phase):
    """Выполнить команду без вывода в отдельной группе процессов; вернуть код завершения.

    Сырой stdout/stderr не накапливается и не транслируется (в них бывают секреты и адреса);
    `lab.sh` ведёт свой маскированный журнал `<state>/lab.log`. Таймаут — отказ `unknown`, отмена
    (SIGTERM/KeyboardInterrupt) и любое иное исключение — проброс дальше; во всех случаях группа
    получает SIGKILL, поэтому `lab.sh`/`docker`-потомки не остаются.
    """
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError:
        raise PrepareError("не удалось запустить %s" % argv[0], phase=phase, status="unknown")
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise PrepareError("превышен предел %s с на фазе %s" % (timeout, phase),
                           phase=phase, status="unknown")
    except BaseException:
        _kill_group(proc)
        raise


def _run_lab(lab_sh, args, env, timeout, phase):
    code = _run([lab_sh] + list(args), env, timeout, phase)
    if code != 0:
        raise PrepareError("команда фазы %s завершилась с кодом %d; журнал — state/lab.log"
                           % (phase, code), phase=phase, status="failed")


# Окружение подпроцессов: только доверенные значения платформы. Унаследованные переменные не
# передаются — иначе `LAB_LOADER_IMAGE`/`LAB_BI_BUILDER_IMAGE`/`COMPOSE_*`/`DOCKER_HOST`/контексты/
# `GIT_*`/токены окружения вызывающего меняли бы образ и адресаты, которые проверяла команда.
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _child_env(state_dir, loader_image):
    """Минимальное окружение runtime-процессов; `LAB_LOADER_IMAGE` — ровно проверенный образ."""
    return {"PATH": os.environ.get("PATH") or DEFAULT_PATH, "LC_ALL": "C", "LANG": "C",
            "LAB_STATE": state_dir, "LAB_LOADER_IMAGE": loader_image}


# --- образы ---


def _image_refs(state_kind, state_dir, runtime_root):
    """Образы, которые будут использованы: base.env полного state, иначе .env.example runtime.

    Возвращает (`refs` — образы для `docker image inspect`, `loader` — образ загрузчика, который
    надо передать подпроцессам). `lab.sh` берёт образ загрузчика `reset-raw` из `.env.example`
    (или `LAB_LOADER_IMAGE`), поэтому проверенный ref передаётся явно: проверяется ровно тот
    образ, который будет запущен, а не одноимённый из другого файла.
    """
    if state_kind == "full":
        raw = _read_state_bytes(os.path.join(state_dir, "base.env"), "state/base.env")
        values = _parse_env(raw, "state/base.env")
        source = "state/base.env"
    else:
        raw = _read_regular_bytes(os.path.join(runtime_root, ".env.example"), ".env.example",
                                  MAX_ENV_BYTES, "images")
        values = _parse_env(raw, ".env.example")
        source = ".env.example"
    absent = [key for key in REQUIRED_IMAGES if not values.get(key)]
    if absent:
        raise PrepareError("в %s нет значений образов: %s" % (source, ", ".join(absent)),
                           phase="images")
    return [values[key] for key in REQUIRED_IMAGES], values["LOADER_IMAGE"]


def _check_images(refs, env, timeouts):
    """Каждый нужный образ обязан быть в локальном хранилище: pull/build не выполняются."""
    missing = []
    for ref in refs:
        if _run(["docker", "image", "inspect", ref], env, timeouts["docker"], "images") != 0:
            missing.append(ref)
    if missing:
        raise PrepareError(
            "локально не подтверждены образы (docker image inspect): %s — pull/build не "
            "выполняются, образы должны быть загружены заранее" % ", ".join(missing),
            phase="images")


# --- bind-параметры решения в base.env ---


def _apply_bindings(state_dir):
    """Дописать LAB_SOLUTION_* в base.env (не перетирая уже заданные значения); `added`/`unchanged`."""
    path = os.path.join(state_dir, "base.env")
    raw = _read_state_bytes(path, "state/base.env")
    values = _parse_env(raw, "state/base.env")
    additions = []
    for key, component in BINDINGS:
        expected = BIND_DIRS[component][0]
        current = values.get(key)
        if current == expected:
            continue
        if current:
            raise PrepareError(
                "в base.env %s уже задан другим путём — значение не перетирается; приведите "
                "state в соответствие вручную" % key, phase="bindings")
        additions.append("%s=%s" % (key, expected))
    if not additions:
        return "unchanged"
    block = "%s\n" % BINDINGS_HEADER + "".join("%s\n" % item for item in additions)
    data = raw if raw.endswith(b"\n") or not raw else raw + b"\n"
    _write_atomic(path, data + block.encode("utf-8"))
    return "added"


# --- raw ---


def _raw_state(work_dir):
    """`done` — загрузка подтверждена маркером; `interrupted` — intent без маркера; `new` — не начинали.

    Маркеры — учётные файлы подготовки: обычный файл нашего uid, ровно 0600, ожидаемое содержимое
    (`loaded=<UTC>`/`started=<UTC>`). Симлинк, чужой владелец/режим, пустой или испорченный маркер —
    отказ: такое состояние не выдаётся ни за `done`, ни за `new` (а не тихо перезаписывается).
    """
    present = {}
    for name, label, pattern in ((RAW_LOADED, "raw-loaded", RAW_LOADED_RE),
                                 (RAW_INTENT, "raw-intent", RAW_INTENT_RE)):
        path = os.path.join(work_dir, name)
        info = _lstat(path, "маркер %s" % label, "state")
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise PrepareError("маркер %s должен быть обычным файлом, не symlink" % label,
                               phase="state")
        if info.st_uid != os.geteuid():
            raise PrepareError("маркер %s принадлежит другому пользователю" % label,
                               phase="state")
        if stat.S_IMODE(info.st_mode) != STATE_FILE_MODE:
            raise PrepareError("маркер %s должен иметь права %04o" % (label, STATE_FILE_MODE),
                               phase="state")
        data = _read_regular_bytes(path, "маркер %s" % label, MAX_STATE_BYTES, "state")
        try:
            text = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            text = ""
        if not pattern.match(text):
            raise PrepareError("маркер %s пустой или испорчен — состояние raw не определить"
                               % label, phase="state")
        present[name] = True
    if present.get(RAW_LOADED):
        return "done"
    if present.get(RAW_INTENT):
        return "interrupted"
    return "new"


# --- подготовка ---


def _prepare(prefix, platform_uid, lab_sh, state_dir, owners, reload_raw, timeouts):
    runtime_root = os.path.dirname(lab_sh)
    _check_installation(prefix, platform_uid, runtime_root, lab_sh, owners)

    _ensure_private_dir(state_dir, "каталог state")
    work_dir = os.path.join(state_dir, INIT_DIR_NAME)
    _ensure_private_dir(work_dir, "каталог state/initialize")

    phase = _Phase()
    with _preparation_lock(os.path.join(work_dir, LOCK_NAME)):
        try:
            return _prepare_locked(state_dir, work_dir, runtime_root, lab_sh, reload_raw,
                                   timeouts, phase)
        except PrepareError as exc:
            try:
                _record(work_dir, status=exc.status, phase=exc.phase, detail=str(exc))
            except PrepareError:
                pass  # исходная ошибка важнее: state.json — учёт шага, не проверка
            raise
        except (Cancelled, KeyboardInterrupt) as exc:
            detail = ("подготовка отменена (%s): состояние не подтверждено, raw-намерение "
                      "сохранено" % type(exc).__name__)
            try:
                _record(work_dir, status="unknown", phase=phase.name, detail=detail)
            except PrepareError:
                pass
            raise PrepareError(detail, phase=phase.name, status="unknown")
        except BaseException as exc:
            detail = "подготовка прервана неожиданной ошибкой (%s)" % type(exc).__name__
            try:
                _record(work_dir, status="unknown", phase=phase.name, detail=detail)
            except PrepareError:
                pass
            raise


def _prepare_locked(state_dir, work_dir, runtime_root, lab_sh, reload_raw, timeouts, phase):
    phase.set("state")
    state_kind = _classify_state(state_dir)
    if state_kind == "partial":
        raise PrepareError(
            "state неполный или испорчен (%s) — секреты не пересоздаются, автоматического "
            "init нет: разберите state вручную" % "; ".join(_state_file_problems(state_dir)),
            phase="state")

    phase.set("raw")
    raw_state = _raw_state(work_dir)
    if raw_state == "done" and reload_raw:
        raise PrepareError(
            "raw уже загружен и подтверждён маркером raw-loaded: --reload-raw применяется "
            "только к прерванной загрузке (intent без маркера); явный общий reset raw — "
            "lab.sh reset-raw --yes", phase="raw")
    if raw_state == "interrupted" and not reload_raw:
        _record(work_dir, status="incomplete", phase="raw",
                detail="raw не подтверждён маркером")
        return {"status": "incomplete", "phase": "raw",
                "detail": "загрузка raw была начата и не подтверждена: автоматический повтор "
                          "не выполняется (raw мог изменить кандидат); повторная загрузка "
                          "фиксированного набора — только явно, с --reload-raw"}

    phase.set("images")
    refs, loader_image = _image_refs(state_kind, state_dir, runtime_root)
    env = _child_env(state_dir, loader_image)
    _check_images(refs, env, timeouts)

    init_done = "skipped"
    if state_kind == "absent":
        phase.set("init")
        _run_lab(lab_sh, ["init"], env, timeouts["init"], "init")
        init_done = "performed"
        if _classify_state(state_dir) != "full":
            raise PrepareError(
                "после init state неполный (%s)" % "; ".join(_state_file_problems(state_dir)),
                phase="init", status="failed")

    phase.set("bindings")
    bindings = _apply_bindings(state_dir)

    phase.set("start")
    _run_lab(lab_sh, ["start"], env, timeouts["start"], "start")
    phase.set("health")
    _run_lab(lab_sh, ["health"], env, timeouts["health"], "health")

    phase.set("raw")
    if raw_state == "done":
        raw = "already"
    else:
        _write_atomic(os.path.join(work_dir, RAW_INTENT),
                      ("started=%s\n" % _utc_now()).encode("utf-8"))
        _run_lab(lab_sh, ["reset-raw", "--yes"], env, timeouts["raw"], "raw")
        _write_atomic(os.path.join(work_dir, RAW_LOADED),
                      ("loaded=%s\n" % _utc_now()).encode("utf-8"))
        raw = "reloaded" if raw_state == "interrupted" else "loaded"

    _record(work_dir, status="ready", phase="ready", init=init_done, bindings=bindings,
            raw=raw)
    return {"status": "ready", "init": init_done, "bindings": bindings, "raw": raw}


@contextlib.contextmanager
def _preparation_lock(path):
    """flock подготовки: два запуска не смешиваются; занятый lock — явный отказ (без ожидания)."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     STATE_FILE_MODE)
    except OSError:
        raise PrepareError("не удалось открыть lock подготовки", phase="lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise PrepareError("подготовка runtime уже выполняется (lock занят)", phase="lock")
    try:
        yield
    finally:
        os.close(fd)


def initialize(prefix="/", platform_uid=0, lab_sh=None, state_dir=None,
               bind_owners=None, reload_raw=False, timeouts=None):
    """Подготовить установленный runtime; вернуть итог (без значений env), не бросая отказов.

    `prefix`, `bind_owners` и `timeouts` — только для локальных тестов на temp-FS и fake
    `lab.sh`/`docker`: в production пути фиксированы, владельцы bind-каталогов — контейнерные
    (50000/10001), значения таймаутов — `TIMEOUTS`.
    """
    timeouts = dict(TIMEOUTS, **(timeouts or {}))
    bind_owners = dict(bind_owners or {})
    owners = {component: tuple(bind_owners.get(component) or (uid, gid))
              for component, (_path, uid, gid) in BIND_DIRS.items()}
    lab = lab_sh or os.path.join(_installed(prefix, RUNTIME_ROOT), "lab.sh")
    state = state_dir or os.environ.get("LAB_STATE") or os.path.join(
        os.path.dirname(lab), STATE_DIR_NAME)
    try:
        return _prepare(prefix, platform_uid, lab, state, owners, reload_raw, timeouts)
    except PrepareError as exc:
        return {"status": exc.status, "phase": exc.phase, "detail": str(exc)}
    except (Cancelled, KeyboardInterrupt):
        # отмена до входа в lock/фазы (например, во время проверки установки): состояние не определено
        return {"status": "unknown", "phase": "validate",
                "detail": "подготовка отменена до начала фаз: состояние не подтверждено"}


def _cancel_on_sigterm(signum, frame):
    raise Cancelled()


@contextlib.contextmanager
def _sigterm_cancellation():
    """SIGTERM → штатная отмена: группа подпроцесса завершается, state — `unknown`."""
    previous = signal.signal(signal.SIGTERM, _cancel_on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="initialize_runtime.py",
        description="Подготовка установленного платформенного runtime (init первый раз, bindings, "
                    "start, health, однократная загрузка raw).")
    parser.add_argument("--reload-raw", action="store_true",
                        help="повторить загрузку raw после начатой и не подтверждённой "
                             "(intent без маркера); если raw уже подтверждён маркером — отказ; "
                             "raw-таблицы заменяются фиксированным набором seed 42")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("отказ: подготовка runtime выполняется от root", file=sys.stderr)
        return EXIT_CODES["blocked"]
    with _sigterm_cancellation():
        result = initialize(reload_raw=args.reload_raw)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
