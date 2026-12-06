#!/usr/bin/env python3
"""Активация уже доставленного release решения на подготовленной ВМ (neral_platform#11).

Доверенная платформенная команда: на ВМ задания берёт release, опубликованный принятым
`receive_solution.py` в `<release-root>/<assignment_id>/<sha>`, независимо сверяет его
manifest/файлы/права/allowlist и раскладывает выбранные компоненты в рабочие bind-каталоги
runtime B2 (`LAB_SOLUTION_DAGS`, `LAB_SOLUTION_DBT` из `state/base.env`). Код решения на хосте
не импортируется и не исполняется: файлы только копируются байтами, а технические проверки идут
только внутри контейнеров платформы.

Что делает команда:
- `dags` → содержимое release копируется внутрь существующего bind-каталога (сам каталог не
  переименовывается: запущенный bind mount видит новые файлы), затем `lab.sh stop/start`;
- `dbt` → то же для проекта dbt, затем `lab.sh dbt -- parse --project-dir /solution` в контейнере;
- `bi` → штатный `lab.sh bi-deploy <release>/bi` (offline builder B2), ничего не собирается на хосте;
- технические проверки: `lab.sh health`, dbt parse, фиксированный DagBag-чек внутри
  `airflow-scheduler` (`docker compose exec`, exit 1 при import errors).
Никакой предметной оценки (формулы, качество ROMI), никаких `reset-raw`/`down -v`/`destroy`:
данные ClickHouse/Postgres и секреты не затрагиваются.

State активации (`--state-dir/<assignment_id>/deploy.json`, каталог 0700, файл 0600, атомарная
запись, flock на задание) честно различает `attempted_sha`, `deployed_sha`, `status`
(`deploying`/`ready`/`deploy_failed`/`unknown`), шаг, признак `partial` (runtime мог частично
обновиться) и `blocked`. `deployed_sha` пишется только после успешных технических проверок;
при отказе прежний `deployed_sha` сохраняется, при отмене/неожиданном исключении состояние
становится `unknown`, а не ложно `ready`.

Границы контракта B2 (важные ограничения этого блока):
- Отсутствие BI в новом release/выборе после ранее развёрнутого BI — точный контрактный блокер
  `blocked_missing_bi_reset`: у B2 нет безопасной команды отключения BI, поэтому команда
  ОТКАЗЫВАЕТ до мутаций, сохраняет `deployed_sha` и не выдаёт старый BI за новую версию. Первый
  деплой без BI допустим только при подтверждённой нейтральной среде BI (нет `/solution/current`
  в запущенном контейнере `bi`); предположение нейтральности не принимается.
- Запуск — от root платформы: bind-каталоги создаёт bootstrap с владельцами контейнеров
  (DAG 50000:50000, dbt 10001:10001), команда проверяет реальные каталоги/владельцев/отсутствие
  symlink и выставляет права/владельца скопированных файлов. Локальные тесты используют uid
  текущего euid; настоящий chown/Docker/Airflow не проверялись.
- Установка на ВМ (bootstrap, следующий блок C1): оба платформенных файла —
  `/usr/local/lib/neral/receive_solution.py` и этот рядом; `lab.sh`, `compose.yml` и `base.env`
  уже разложены runtime B2. Команда не строит новый общий CLI/сервис и не является полной
  orchestration fetch→A3 refresh→delivery→activate.
"""

import argparse
import fcntl
import hashlib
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

import receive_solution  # noqa: E402  — принятая проверка уже доставленного release

ASSIGNMENT_RE = receive_solution.ASSIGNMENT_RE
SHA_RE = receive_solution.SHA_RE
RELEASE_ROOT = receive_solution.RELEASE_ROOT
MANIFEST_NAME = receive_solution.MANIFEST_NAME
PRIVATE_MODE = receive_solution.PRIVATE_MODE
FILE_MODE = receive_solution.FILE_MODE
MAX_FILES = receive_solution.MAX_FILES
MAX_FILE_BYTES = receive_solution.MAX_FILE_BYTES
MAX_TOTAL_BYTES = receive_solution.MAX_TOTAL_BYTES
MAX_MANIFEST_BYTES = receive_solution.MAX_MANIFEST_BYTES

COMPONENTS = ("dags", "dbt", "bi")
COMPONENT_PATHS = {"dags": "airflow/dags", "dbt": "dbt", "bi": "bi"}
# владельцы рабочих bind-каталогов контейнеров B2 (README lab/runtime: airflow uid 50000, dbt uid 10001)
DEFAULT_OWNERS = {"dags": (50000, 50000), "dbt": (10001, 10001)}
# сгенерированное контейнерами внутри bind-каталога не является кодом решения и не удаляется
RESERVED_ENTRIES = {"dags": frozenset({"__pycache__"}), "dbt": frozenset({"target"})}
BIND_ENV = {"dags": "LAB_SOLUTION_DAGS", "dbt": "LAB_SOLUTION_DBT"}
WORK_DIR_MODE = 0o755
WORK_FILE_MODE = 0o644
MAX_STATE_BYTES = 64 * 1024
MAX_ENV_BYTES = 64 * 1024
READ_CHUNK = 64 * 1024

DAG_CHECK_CODE = ("import sys; from airflow.models import DagBag; "
                  "sys.exit(1 if DagBag().import_errors else 0)")
BI_NEUTRAL_CODE = ("import os, sys; "
                   "sys.exit(0 if not os.path.lexists('/solution/current') else 1)")
TIMEOUTS = {"stop": 120, "start": 180, "health": 360, "dbt": 240, "bi": 420,
            "dag": 120, "neutral": 60}
STATUSES = ("deploying", "ready", "deploy_failed", "unknown")
BLOCKED_MISSING_BI_RESET = "blocked_missing_bi_reset"
UNKNOWN_STATE = "состояние неизвестно; runtime мог частично обновиться"


class ActivationError(Exception):
    """Отказ активации; текст безопасен для печати (без путей окружения и сырого вывода)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


class _PlatformTimeout(Exception):
    """Истёк deadline одного платформенного подпроцесса."""


def _no_duplicates(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise ActivationError("повторяющийся ключ в JSON")
        doc[key] = value
    return doc


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _validate_assignment(assignment_id):
    if not isinstance(assignment_id, str) or not ASSIGNMENT_RE.fullmatch(assignment_id):
        raise ActivationError("неверный assignment id: ожидается [A-Za-z0-9_-], 1-64 символа")
    return assignment_id


def _validate_sha(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ActivationError("неверный sha: ожидается полный 40-hex commit SHA")
    return sha


def _normalize_components(components):
    """Явный выбор компонентов: список/строка; пустой выбор допустим."""
    if isinstance(components, str):
        raw = [part.strip() for part in components.split(",")]
        components = [part for part in raw if part]
    if not isinstance(components, (list, tuple)):
        raise ActivationError("неверный список компонентов")
    result = []
    for item in components:
        if item not in COMPONENTS:
            raise ActivationError("неизвестный компонент активации: %s" % item)
        if item in result:
            raise ActivationError("компонент указан дважды: %s" % item)
        result.append(item)
    return tuple(sorted(result))


def _require_private_dir(path, label):
    """Существующий каталог ровно 0700 нашего uid, не symlink; иначе отказ."""
    try:
        info = os.lstat(path)
    except OSError:
        raise ActivationError("%s не найден" % label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ActivationError("%s должен быть каталогом, не symlink" % label)
    if info.st_uid != os.geteuid():
        raise ActivationError("%s принадлежит другому пользователю" % label)
    if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
        raise ActivationError("%s должен иметь права 0700" % label)


def _read_regular(path, label, max_bytes, required_mode=None):
    try:
        info = os.lstat(path)
    except OSError:
        raise ActivationError("%s не найден" % label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ActivationError("%s должен быть обычным файлом, не symlink" % label)
    if required_mode is not None and stat.S_IMODE(info.st_mode) != required_mode:
        raise ActivationError("%s должен иметь права %04o" % (label, required_mode))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise ActivationError("%s не читается" % label)
    try:
        opened = os.lstat(path)
        if stat.S_ISLNK(opened.st_mode) or not stat.S_ISREG(opened.st_mode):
            raise ActivationError("%s подменён во время чтения" % label)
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
            raise ActivationError("%s больше предела" % label)
        return raw
    finally:
        os.close(fd)


def _require_platform_files(runtime_dir, lab_sh, lab_state):
    _require_private_dir(runtime_dir, "каталог runtime")
    _require_private_dir(lab_state, "каталог runtime state")
    for path, label in ((lab_sh, "lab.sh"), (os.path.join(runtime_dir, "compose.yml"),
                                             "compose.yml")):
        _read_regular(path, label, MAX_ENV_BYTES)
    for name in ("base.env", "secret.env"):
        info = os.lstat(os.path.join(lab_state, name))
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ActivationError("runtime state %s должен быть обычным файлом" % name)
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ActivationError("runtime state %s доступен не только владельцу" % name)


def _read_base_env(lab_state):
    raw = _read_regular(os.path.join(lab_state, "base.env"), "base.env", MAX_ENV_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ActivationError("base.env runtime повреждён")
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        values[key] = value
    return values


def _require_bind_dir(raw_path, component, owner):
    """Рабочий bind-каталог bootstrap: абсолютный реальный путь, владелец контейнера, не symlink."""
    if not raw_path or not raw_path.startswith("/"):
        raise ActivationError(
            "рабочий bind-каталог %s не задан платформой в base.env (нужен bootstrap)"
            % BIND_ENV[component])
    if os.path.realpath(raw_path) != os.path.normpath(raw_path):
        raise ActivationError("путь рабочего bind-каталога %s содержит symlink" % BIND_ENV[component])
    try:
        info = os.lstat(raw_path)
    except OSError:
        raise ActivationError("рабочий bind-каталог %s не создан bootstrap" % BIND_ENV[component])
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ActivationError("рабочий bind-каталог %s не является каталогом" % BIND_ENV[component])
    uid, gid = owner
    if info.st_uid != uid or info.st_gid != gid:
        raise ActivationError(
            "рабочий bind-каталог %s принадлежит не контейнеру (нужны uid/gid %d:%d)"
            % (BIND_ENV[component], uid, gid))
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise ActivationError("рабочий bind-каталог %s доступен на запись группе/другим"
                              % BIND_ENV[component])
    return raw_path


def _safe_release_error(message):
    return ActivationError("release не прошёл проверку: %s" % message, step="release_verify")


def verify_release(release_root, assignment_id, sha):
    """Сверить уже доставленный release принятыми функциями receiver-а.

    Проверяются manifest/файлы/размеры/хеши/права/allowlist и отсутствие symlink; независимого
    набора хешей от commit на ВМ нет (delivery сверяет снимок на lab-ctl). Возвращает каталог
    release и отсортированный список (path, size, sha256).
    """
    try:
        receive_solution._require_release_root(release_root)
    except receive_solution.ReceiveError as exc:
        raise _safe_release_error(str(exc))
    assignment_dir = os.path.join(release_root, assignment_id)
    try:
        info = os.lstat(assignment_dir)
    except OSError:
        raise _safe_release_error("каталог задания отсутствует")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or \
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
        raise _safe_release_error("каталог задания небезопасен (тип/владелец/права)")
    release = os.path.join(assignment_dir, sha)
    if not os.path.lexists(release):
        raise ActivationError("release не доставлен: каталога точного SHA нет", step="release_verify")
    try:
        doc = receive_solution._load_manifest(release)
        if doc.get("assignment_id") != assignment_id or doc.get("commit") != sha:
            raise _safe_release_error("manifest относится к другому заданию/SHA")
        items = doc.get("files")
        if not isinstance(items, list) or len(items) > MAX_FILES:
            raise _safe_release_error("manifest повреждён или содержит слишком много файлов")
        if not isinstance(doc.get("total_files"), int) or isinstance(doc["total_files"], bool) or \
                not isinstance(doc.get("total_bytes"), int) or isinstance(doc["total_bytes"], bool):
            raise _safe_release_error("manifest повреждён")
        entries = []
        seen = set()
        total = 0
        for item in items:
            if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
                raise _safe_release_error("manifest повреждён")
            path = receive_solution._check_relative_path(item["path"])
            size = item["size"]
            digest = item["sha256"]
            if not isinstance(size, int) or isinstance(size, bool) or size < 0 or \
                    size > MAX_FILE_BYTES:
                raise _safe_release_error("размер файла недопустим")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise _safe_release_error("sha256 файла недопустим")
            key = path.casefold()
            if key in seen:
                raise _safe_release_error("дубль или регистровая коллизия путей")
            seen.add(key)
            total += size
            entries.append((path, size, digest))
        if total > MAX_TOTAL_BYTES or doc["total_files"] != len(entries) or \
                doc["total_bytes"] != total:
            raise _safe_release_error("итоги manifest не совпадают с файлами")
        header = {"assignment_id": assignment_id, "commit": sha,
                  "total_files": doc["total_files"], "total_bytes": doc["total_bytes"],
                  "files": items}
        expected = {path: (size, digest) for path, size, digest in entries}
        receive_solution._verify_release(release, header, expected)
    except receive_solution.ReceiveError as exc:
        raise _safe_release_error(str(exc))
    except (KeyError, TypeError, ValueError):
        raise _safe_release_error("manifest повреждён")
    entries.sort()
    return release, entries


def _component_paths(entries, component):
    prefix = COMPONENT_PATHS[component] + "/"
    return [(path, size, digest) for path, size, digest in entries if path.startswith(prefix)]


def _present_components(entries):
    return {component: bool(_component_paths(entries, component)) for component in COMPONENTS}


def _has_bi_api(entries):
    return any(path == "bi/api/main.py" for path, _size, _digest in entries)


def _previous_bi(previous):
    if not previous:
        return "neutral"
    components = previous.get("components")
    if isinstance(components, dict) and "bi" in components:
        return components["bi"]
    if previous.get("deployed_sha"):
        return "unknown"
    return "neutral"


def _bi_transition_blocked(previous, deploy_bi):
    """Отказ до мутаций, если прежний BI нельзя безопасно отключить средствами B2."""
    if deploy_bi:
        return None
    state = _previous_bi(previous)
    if state in ("deployed", "unknown"):
        return ("прежний BI развёрнут/его состояние неизвестно, а новый release/выбор без BI: "
                "B2 не умеет безопасно отключать BI")
    return None


def _state_paths(state_dir, assignment_id):
    assignment_dir = os.path.join(state_dir, assignment_id)
    return assignment_dir, os.path.join(assignment_dir, "deploy.json")


def _ensure_state_dir(state_dir, assignment_id):
    assignment_dir, path = _state_paths(state_dir, assignment_id)
    if os.path.lexists(assignment_dir):
        info = os.lstat(assignment_dir)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or \
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise ActivationError("каталог state активации небезопасен (тип/владелец/права)")
    else:
        os.mkdir(assignment_dir, PRIVATE_MODE)
        os.chmod(assignment_dir, PRIVATE_MODE)
    return assignment_dir, path


def _load_state(path, assignment_id):
    if not os.path.lexists(path):
        return None
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or \
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != FILE_MODE:
        raise ActivationError("state активации небезопасен (тип/владелец/права)")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise ActivationError("state активации не читается")
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_STATE_BYTES + 1)
    except OSError:
        raise ActivationError("state активации не читается")
    if len(raw) > MAX_STATE_BYTES:
        raise ActivationError("state активации больше предела")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise ActivationError("state активации повреждён")
    if not isinstance(doc, dict) or doc.get("assignment_id") != assignment_id:
        raise ActivationError("state активации относится к другому заданию")
    if doc.get("status") not in STATUSES:
        raise ActivationError("state активации повреждён: неизвестный статус")
    for key in ("attempted_sha", "deployed_sha"):
        value = doc.get(key)
        if value is not None and (not isinstance(value, str) or not SHA_RE.fullmatch(value)):
            raise ActivationError("state активации повреждён: %s" % key)
    components = doc.get("components")
    if components is not None and not isinstance(components, dict):
        raise ActivationError("state активации повреждён: components")
    selected = doc.get("selected")
    if selected is not None and (not isinstance(selected, list) or
                                 any(item not in COMPONENTS for item in selected)):
        raise ActivationError("state активации повреждён: selected")
    return doc


def _write_state(path, doc):
    raw = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path + ".tmp.%d" % os.getpid()
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     FILE_MODE)
        try:
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ActivationError("не удалось записать state активации")


def _base_state(previous, assignment_id, sha, selected, status, step, partial, blocked=None):
    doc = {
        "assignment_id": assignment_id,
        "attempted_sha": sha,
        "attempted_at": _now(),
        "status": status,
        "step": step,
        "partial": bool(partial),
        "blocked": blocked,
        "deployed_sha": (previous or {}).get("deployed_sha"),
        "deployed_at": (previous or {}).get("deployed_at"),
        "components": (previous or {}).get("components"),
        "selected": list(selected),
    }
    return doc


def _lock_assignment(state_dir, assignment_id):
    assignment_dir, _path = _ensure_state_dir(state_dir, assignment_id)
    lock_path = os.path.join(assignment_dir, ".lock")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
    except OSError:
        raise ActivationError("lock-файл активации не создаётся")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ActivationError("другая активация этого задания уже выполняется")
    return fd


def _kill_group(proc):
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
            raise _PlatformTimeout()
        try:
            return proc.wait(timeout=min(0.1, left))
        except subprocess.TimeoutExpired:
            continue


def _run_platform(command, env, timeout, step):
    """Ограниченный вызов платформенной команды: своя process group, deadline, без сырого вывода."""
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, bufsize=0,
                                start_new_session=True)
    except OSError as exc:
        raise ActivationError("шаг %s: команда не запустилась (%s)"
                              % (step, exc.strerror or exc.__class__.__name__), step)
    stdout_fd = proc.stdout.fileno()
    stderr_fd = proc.stderr.fileno()
    for fd in (stdout_fd, stderr_fd):
        os.set_blocking(fd, False)
    deadline = time.monotonic() + timeout
    pending = {stdout_fd, stderr_fd}
    try:
        while pending:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _PlatformTimeout()
            ready, _, _ = select.select(list(pending), [], [], min(left, 0.5))
            for fd in ready:
                try:
                    chunk = os.read(fd, READ_CHUNK)
                except BlockingIOError:
                    continue
                if not chunk:
                    pending.discard(fd)
        return _wait_bounded(proc, deadline)
    except _PlatformTimeout:
        _kill_group(proc)
        raise ActivationError("шаг %s: команда не завершилась за %g с; %s"
                              % (step, timeout, UNKNOWN_STATE), step)
    except BaseException:
        _kill_group(proc)
        raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


def _platform_env(lab_state):
    """Окружение платформенных команд: без токенов, облачных переменных и пользовательского SSH."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C",
            "LAB_STATE": lab_state}


def _run_lab(lab_sh, lab_state, args, timeout, step):
    code = _run_platform([lab_sh] + list(args), _platform_env(lab_state), timeout, step)
    if code != 0:
        raise ActivationError("шаг %s: lab.sh завершился с кодом %d" % (step, code), step)


def _compose_exec_command(docker, runtime_dir, lab_state, service, code):
    return [docker, "compose",
            "--project-directory", runtime_dir,
            "--env-file", os.path.join(lab_state, "base.env"),
            "--env-file", os.path.join(lab_state, "secret.env"),
            "-f", os.path.join(runtime_dir, "compose.yml"),
            "exec", "-T", service, "python3", "-c", code]


def _neutral_bi_confirmed(docker, runtime_dir, lab_state, timeout):
    """Подтвердить нейтральную среду BI: в контейнере bi нет /solution/current."""
    if not docker:
        return False
    try:
        code = _run_platform(
            _compose_exec_command(docker, runtime_dir, lab_state, "bi", BI_NEUTRAL_CODE),
            _platform_env(lab_state), timeout, "bi_neutral_check")
    except ActivationError:
        return False
    return code == 0


def _dag_check(docker, runtime_dir, lab_state, timeout):
    if not docker:
        raise ActivationError("шаг dag_check: системный docker не найден", "dag_check")
    code = _run_platform(
        _compose_exec_command(docker, runtime_dir, lab_state, "airflow-scheduler", DAG_CHECK_CODE),
        _platform_env(lab_state), timeout, "dag_check")
    if code != 0:
        raise ActivationError("шаг dag_check: в Airflow есть ошибки импорта DAG (код %d)" % code,
                              "dag_check")


def _remove_entry(path):
    info = os.lstat(path)
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _clean_component_dir(bind_dir, component):
    for name in os.listdir(bind_dir):
        if name in RESERVED_ENTRIES[component]:
            continue
        _remove_entry(os.path.join(bind_dir, name))


def _copy_file(source, target, size, digest, uid, gid, step):
    try:
        src_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise ActivationError("шаг %s: файл release не читается (%s)"
                              % (step, exc.strerror or exc.__class__.__name__), step)
    try:
        info = os.fstat(src_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ActivationError("шаг %s: release изменился во время активации" % step, step)
        try:
            dst_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW |
                             os.O_CLOEXEC, WORK_FILE_MODE)
        except OSError as exc:
            raise ActivationError("шаг %s: рабочий файл не создаётся (%s)"
                                  % (step, exc.strerror or exc.__class__.__name__), step)
        hasher = hashlib.sha256()
        remaining = size
        try:
            while remaining:
                chunk = os.read(src_fd, min(READ_CHUNK, remaining))
                if not chunk:
                    raise ActivationError("шаг %s: release изменился во время активации" % step, step)
                hasher.update(chunk)
                remaining -= len(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dst_fd, view):]
            if os.read(src_fd, 1):
                raise ActivationError("шаг %s: release изменился во время активации" % step, step)
            if hasher.hexdigest() != digest:
                raise ActivationError("шаг %s: sha256 файла release не совпал" % step, step)
            os.fchmod(dst_fd, WORK_FILE_MODE)
            try:
                os.fchown(dst_fd, uid, gid)
            except OSError as exc:
                raise ActivationError("шаг %s: не удалось выставить владельца файла (%s)"
                                      % (step, exc.strerror or exc.__class__.__name__), step)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


def _apply_component(release_dir, entries, component, bind_dir, owner, step):
    """Скопировать компонент внутрь существующего bind-каталога, не переименовывая его."""
    prefix = COMPONENT_PATHS[component] + "/"
    items = [(path[len(prefix):], size, digest)
             for path, size, digest in _component_paths(entries, component)]
    uid, gid = owner
    try:
        _clean_component_dir(bind_dir, component)
        directories = set()
        for rel, _size, _digest in items:
            parts = rel.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                directories.add("/".join(parts[:index]))
        for rel_dir in sorted(directories):
            target = os.path.join(bind_dir, rel_dir)
            os.makedirs(target, mode=WORK_DIR_MODE, exist_ok=True)
            info = os.lstat(target)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ActivationError("шаг %s: рабочий каталог подменён" % step, step)
            os.chmod(target, WORK_DIR_MODE)
            os.chown(target, uid, gid)
        for rel, size, digest in items:
            _copy_file(os.path.join(release_dir, prefix + rel), os.path.join(bind_dir, rel),
                       size, digest, uid, gid, step)
    except ActivationError:
        raise
    except OSError as exc:
        raise ActivationError("шаг %s: сбой файловой системы (%s)"
                              % (step, exc.strerror or exc.__class__.__name__), step)


def _is_repeat(previous, sha, selected):
    return bool(previous) and previous.get("status") == "ready" and \
        previous.get("deployed_sha") == sha and \
        list(previous.get("selected") or []) == list(selected)


def _previous_updated(previous, component):
    components = (previous or {}).get("components")
    return isinstance(components, dict) and components.get(component) == "updated"


def _clear_component(bind_dir, component, step):
    """Убрать прежний код компонента из bind-каталога; сгенерированное контейнерами сохраняется."""
    try:
        _clean_component_dir(bind_dir, component)
    except OSError as exc:
        raise ActivationError("шаг %s: сбой файловой системы (%s)"
                              % (step, exc.strerror or exc.__class__.__name__), step)


def _refuse(state_path, previous, assignment_id, sha, selected, message, step,
            blocked=None, partial=False):
    doc = _base_state(previous, assignment_id, sha, selected, "deploy_failed", step, partial,
                      blocked)
    try:
        _write_state(state_path, doc)
    except ActivationError as exc:
        message = "%s; %s" % (message, exc)
    raise ActivationError(message, step=step)


def activate_release(assignment_id, sha, release_root, runtime_dir, lab_state, state_dir,
                     components, owners=None, timeouts=None, lab_sh=None, docker_binary=None):
    """Активировать доставленный release; вернуть безопасный итог, при отказе — ActivationError."""
    assignment_id = _validate_assignment(assignment_id)
    sha = _validate_sha(sha)
    selected = _normalize_components(components)
    owners = dict(DEFAULT_OWNERS, **(owners or {}))
    timeouts = dict(TIMEOUTS, **(timeouts or {}))
    _require_private_dir(state_dir, "каталог state")
    _require_private_dir(lab_state, "каталог runtime state")
    lab_sh = lab_sh or os.path.join(runtime_dir, "lab.sh")
    _require_platform_files(runtime_dir, lab_sh, lab_state)
    docker = docker_binary if docker_binary is not None else shutil.which("docker")

    lock_fd = _lock_assignment(state_dir, assignment_id)
    try:
        _assignment_dir, state_path = _state_paths(state_dir, assignment_id)
        previous = _load_state(state_path, assignment_id)
        try:
            release_dir, entries = verify_release(release_root, assignment_id, sha)
        except ActivationError as exc:
            _refuse(state_path, previous, assignment_id, sha, selected, str(exc),
                    exc.step or "release_verify")
        present = _present_components(entries)
        for component in selected:
            if not present[component]:
                _refuse(state_path, previous, assignment_id, sha, selected,
                        "явно выбранный компонент %s отсутствует в release" % component, "precheck")
        if "bi" in selected and not _has_bi_api(entries):
            _refuse(state_path, previous, assignment_id, sha, selected,
                    "в release нет bi/api/main.py: штатный lab.sh bi-deploy не может его развернуть",
                    "precheck")
        if previous and previous.get("deployed_sha") and \
                not isinstance(previous.get("components"), dict):
            _refuse(state_path, previous, assignment_id, sha, selected,
                    "состояние компонентов прежнего деплоя неизвестно: нельзя доказать, что старый "
                    "код компонента заменён или убран", "precheck")
        base_env = _read_base_env(lab_state)
        # компонент, не выбранный в новом release, но развёрнутый ранее, обязан быть убран из
        # bind-каталога: старый код не должен остаться как часть новой версии
        clears = tuple(component for component in ("dags", "dbt")
                       if component not in selected and _previous_updated(previous, component))
        binds = {}
        for component in ("dags", "dbt"):
            if component in selected or component in clears:
                binds[component] = _require_bind_dir(base_env.get(BIND_ENV[component]), component,
                                                     owners[component])
        deploy_bi = "bi" in selected
        blocked = _bi_transition_blocked(previous, deploy_bi)
        if blocked:
            _refuse(state_path, previous, assignment_id, sha, selected, blocked,
                    "precheck", blocked=BLOCKED_MISSING_BI_RESET)
        if not deploy_bi and not _neutral_bi_confirmed(docker, runtime_dir, lab_state,
                                                       timeouts["neutral"]):
            _refuse(state_path, previous, assignment_id, sha, selected,
                    "нейтральная среда BI не подтверждена (нет запущенного контейнера bi или в нём "
                    "есть прежний /solution/current): B2 не умеет безопасно отключать BI",
                    "bi_neutral_check", blocked=BLOCKED_MISSING_BI_RESET)

        recheck = _is_repeat(previous, sha, selected)
        _write_state(state_path, _base_state(previous, assignment_id, sha, selected, "deploying",
                                             "recheck" if recheck else "apply", True))
        current_step = "recheck" if recheck else "apply"
        try:
            if recheck:
                _run_lab(lab_sh, lab_state, ["health"], timeouts["health"], "health")
                current_step = "dbt_check"
                if "dbt" in selected:
                    _run_lab(lab_sh, lab_state,
                             ["dbt", "--", "parse", "--project-dir", "/solution"],
                             timeouts["dbt"], "dbt_check")
                current_step = "dag_check"
                if "dags" in selected:
                    _dag_check(docker, runtime_dir, lab_state, timeouts["dag"])
                component_state = dict(previous.get("components") or {})
            else:
                dags_touched = "dags" in selected or "dags" in clears
                if dags_touched:
                    current_step = "stop"
                    _run_lab(lab_sh, lab_state, ["stop"], timeouts["stop"], "stop")
                if "dags" in selected:
                    current_step = "copy_dags"
                    _apply_component(release_dir, entries, "dags", binds["dags"],
                                     owners["dags"], "copy_dags")
                elif "dags" in clears:
                    current_step = "clear_dags"
                    _clear_component(binds["dags"], "dags", "clear_dags")
                if "dbt" in selected:
                    current_step = "copy_dbt"
                    _apply_component(release_dir, entries, "dbt", binds["dbt"],
                                     owners["dbt"], "copy_dbt")
                elif "dbt" in clears:
                    current_step = "clear_dbt"
                    _clear_component(binds["dbt"], "dbt", "clear_dbt")
                if dags_touched:
                    current_step = "start"
                    _run_lab(lab_sh, lab_state, ["start"], timeouts["start"], "start")
                current_step = "health"
                _run_lab(lab_sh, lab_state, ["health"], timeouts["health"], "health")
                current_step = "dbt_check"
                if "dbt" in selected:
                    _run_lab(lab_sh, lab_state,
                             ["dbt", "--", "parse", "--project-dir", "/solution"],
                             timeouts["dbt"], "dbt_check")
                current_step = "dag_check"
                if "dags" in selected:
                    _dag_check(docker, runtime_dir, lab_state, timeouts["dag"])
                current_step = "bi_deploy"
                if deploy_bi:
                    _run_lab(lab_sh, lab_state, ["bi-deploy", os.path.join(release_dir, "bi")],
                             timeouts["bi"], "bi_deploy")
                    current_step = "final_health"
                    _run_lab(lab_sh, lab_state, ["health"], timeouts["health"], "final_health")
                component_state = {}
                for component in COMPONENTS:
                    if component == "bi":
                        component_state["bi"] = "deployed" if deploy_bi else "neutral"
                    elif component in selected:
                        component_state[component] = "updated"
                    elif component in clears:
                        component_state[component] = "absent"
                    else:
                        component_state[component] = "skipped"
        except ActivationError as exc:
            doc = _base_state(previous, assignment_id, sha, selected, "deploy_failed",
                              exc.step or current_step, not recheck)
            try:
                _write_state(state_path, doc)
            except ActivationError as write_exc:
                raise ActivationError("%s; %s" % (exc, write_exc), step=exc.step) from None
            raise
        except BaseException:
            doc = _base_state(previous, assignment_id, sha, selected, "unknown",
                              current_step, not recheck)
            try:
                _write_state(state_path, doc)
            except ActivationError:
                pass
            raise

        doc = _base_state(previous, assignment_id, sha, selected, "ready", "done", False)
        doc["deployed_sha"] = sha
        doc["deployed_at"] = _now()
        doc["components"] = component_state
        try:
            _write_state(state_path, doc)
        except ActivationError as exc:
            raise ActivationError("%s; %s" % (UNKNOWN_STATE, exc), step="state_write") from None
        return {
            "assignment_id": assignment_id,
            "status": "ready",
            "attempted_sha": sha,
            "deployed_sha": sha,
            "step": "done",
            "partial": False,
            "blocked": None,
            "selected": list(selected),
            "components": component_state,
        }
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _sigterm_to_exit(signum, _frame):
    raise SystemExit(128 + signum)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="activate_solution.py",
        description="Активация доставленного release решения на подготовленной ВМ задания.")
    parser.add_argument("--assignment-id", required=True, help="идентификатор задания")
    parser.add_argument("--sha", required=True, help="полный 40-hex commit SHA доставленного release")
    parser.add_argument("--release-root", default=RELEASE_ROOT,
                        help="корень release receiver-а (по умолчанию /srv/lab/solutions)")
    parser.add_argument("--runtime-dir", required=True,
                        help="каталог runtime B2 (lab.sh, compose.yml)")
    parser.add_argument("--lab-state", default=None,
                        help="каталог state runtime B2 (по умолчанию <runtime-dir>/state)")
    parser.add_argument("--state-dir", required=True,
                        help="каталог state активации (0700, отдельно от A3/C2)")
    parser.add_argument("--components", required=True,
                        help="явный выбор компонентов через запятую: dags,dbt,bi")
    args = parser.parse_args(argv)
    lab_state = args.lab_state or os.path.join(args.runtime_dir, "state")
    previous = signal.signal(signal.SIGTERM, _sigterm_to_exit)
    try:
        result = activate_release(args.assignment_id, args.sha, args.release_root,
                                  args.runtime_dir, lab_state, args.state_dir, args.components)
    except ActivationError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # неожиданное исключение: state уже unknown, сырой вывод не печатаем
        print("отказ: внутренняя ошибка активации (%s); %s"
              % (exc.__class__.__name__, UNKNOWN_STATE), file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
