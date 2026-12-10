#!/usr/bin/env python3
"""Подготовка снимка решения задания на точном SHA из локального Git mirror (neral_platform#11).

Команда формирования закрытого каталога из поддерживаемых путей решения (`airflow/dags/`, `dbt/`,
`bi/`) для последующей доставки на ВМ задания. Mirror — недоверенный источник: код, hooks,
фильтры, submodules и checkout дерева не исполняются. Чтение только объектов Git (`ls-tree`
+ `cat-file --batch`), поэтому кандидатский `.gitattributes`/фильтры не влияют на байты снимка,
а repo-local config mirror не получает внешних эффектов: неявная загрузка отсутствующих объектов
(promisor/partial clone) и любой транспорт запрещены окружением git. Сеть, Gitea и credentials —
вне этой команды (блок интеграции деплоя).

Снимок: каталог `<output-parent>/<assignment_id>/<sha>/`, каталоги ровно 0700, файлы 0600,
`manifest.json` с commit и относительными путями/размерами/sha256. Публикация — атомарный
`renameat2(RENAME_NOREPLACE)` staging-каталога после сверки с объектами commit: существующий
destination (в том числе чужой пустой каталог) не заменяется, а сверяется с объектами commit;
повтором того же SHA принимается только снимок, совпавший с этими объектами. Ошибка не оставляет
готовый снимок.
"""

import argparse
import ctypes
import errno
import hashlib
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ASSIGNMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Поддерживаемые верхние пути решения (body #11, lab/docs/architecture.md). BI дополнительно
# ограничивает `lab.sh bi-deploy`; здесь правило runtime не ослабляется и не дублируется.
SOLUTION_PATHS = ("airflow/dags", "dbt", "bi")
# Immutable снимок сдачи (#45, C1a): те же каталоги решения плюс инертные материалы репозитория
# (README/AGENTS/документация/SQL/навыки агента). Это отдельный явно ограниченный allowlist —
# deploy-allowlist `SOLUTION_PATHS` НЕ ослабляется, submission-снимок никогда не доставляется на ВМ.
SUBMISSION_DIRS = ("airflow/dags", "dbt", "bi", "docs", "sql", ".agents/skills")
SUBMISSION_FILES = ("README.md", "AGENTS.md")
KIND_DEPLOYMENT = "deployment"
KIND_SUBMISSION = "submission"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MANIFEST_NAME = "manifest.json"
STAGING_PREFIX = ".staging-"
# Лимиты те же, что для шаблона задания (gitea_api.MAX_TEMPLATE_*): malicious mirror не должен
# исчерпать диск/память ни списком дерева, ни блобами.
MAX_FILES = 2000
MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_TREE_LIST_BYTES = 4 * 1024 * 1024
PRIVATE_MODE = 0o700
FILE_MODE = 0o600
GIT_TIMEOUT = 120
READ_CHUNK = 64 * 1024
MAX_HEADER_BYTES = 256
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_LIBC = None


class SnapshotError(Exception):
    """Отказ подготовки; текст безопасен для печати (без содержимого файлов и адресов)."""


class _PipeTimeout(Exception):
    """Истёк общий deadline работы с pipe дочернего git."""


class Limits:
    """Явные пределы снимка; тесты задают меньшие значения."""

    def __init__(self, max_files=MAX_FILES, max_file_bytes=MAX_FILE_BYTES,
                 max_total_bytes=MAX_TOTAL_BYTES):
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes


def _git_env(tmp_home):
    """Окружение git без пользовательского/системного конфига и без внешних эффектов.

    Repo-local config этим не отключается (git читает его всегда), поэтому его внешние действия
    исключаются отдельно: `GIT_NO_LAZY_FETCH` запрещает неявную загрузку отсутствующих объектов
    из promisor-remote (partial clone/lazy fetch), `GIT_ALLOW_PROTOCOL` без значений запрещает
    любой транспорт, если он всё же будет затребован. Недостающий объект — отказ, не загрузка.
    """
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": tmp_home,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.path.join(tmp_home, "gitconfig-absent"),
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }


def _git_cmd(repo, args):
    git = shutil.which("git")
    if not git:
        raise SnapshotError("системный git не найден")
    # --no-replace-objects: объекты платформенного mirror неподменяемы replace-ссылками mirror.
    return [git, "--no-replace-objects", "-C", repo] + list(args)


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise _PipeTimeout()
    return left


def _read_pipe_bounded(fd, limit, deadline):
    """Чтение pipe git с общим deadline; читается не больше limit+1 байт."""
    chunks = []
    total = 0
    while total <= limit:
        ready, _, _ = select.select([fd], [], [], _remaining(deadline))
        if not ready:
            raise _PipeTimeout()
        chunk = os.read(fd, min(READ_CHUNK, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _drain_pipe(fd, deadline):
    """Опустошение pipe с тем же deadline: процесс не встаёт на заполненном pipe, память не растёт."""
    while True:
        ready, _, _ = select.select([fd], [], [], _remaining(deadline))
        if not ready:
            raise _PipeTimeout()
        if not os.read(fd, READ_CHUNK):
            return


def _wait_git(proc, deadline):
    try:
        return proc.wait(timeout=_remaining(deadline))
    except subprocess.TimeoutExpired:
        raise _PipeTimeout()


def _terminate_git(proc):
    """Гарантированное завершение и сбор дочернего процесса, в том числе после ошибки."""
    if proc.poll() is None:
        proc.kill()
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    proc.wait()


def _run_git(repo, args, env, timeout):
    try:
        proc = subprocess.run(_git_cmd(repo, args), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise SnapshotError("git %s не завершился за %g с" % (args[0], timeout))
    except OSError as exc:
        raise SnapshotError("git %s не запустился: %s" % (args[0], exc.strerror))
    if proc.returncode != 0:
        raise SnapshotError("git %s завершился с кодом %d" % (args[0], proc.returncode))
    return proc.stdout


def _run_git_bounded(repo, args, env, limit, timeout):
    """stdout git с жёстким пределом и deadline: большое дерево и зависший git не держат процесс."""
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(_git_cmd(repo, args), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                bufsize=0)
    except OSError as exc:
        raise SnapshotError("git %s не запустился: %s" % (args[0], exc.strerror))
    try:
        try:
            out = _read_pipe_bounded(proc.stdout.fileno(), limit, deadline)
            if len(out) > limit:
                raise SnapshotError("дерево решения больше предела списка (%d байт)" % limit)
            _drain_pipe(proc.stderr.fileno(), deadline)
            returncode = _wait_git(proc, deadline)
        except _PipeTimeout:
            raise SnapshotError("git %s не завершился за %g с" % (args[0], timeout))
        except OSError as exc:
            raise SnapshotError("git %s прервался: %s" % (args[0], exc.__class__.__name__))
    finally:
        _terminate_git(proc)
    if returncode != 0:
        raise SnapshotError("git %s завершился с кодом %d" % (args[0], returncode))
    return out


def _check_relative_path(path, dirs=SOLUTION_PATHS, files=()):
    """Разрешённый относительный путь внутри allowlist или отказ (traversal, управляющие имена).

    `dirs` — каталоги (1 или 2 сегмента); путь обязан лежать строго внутри каталога (`len(parts)>1`),
    поэтому top-level файл с именем каталога (`bi`, `dbt`) в снимок НЕ попадает. `files` — точные
    top-level файлы (`README.md`, `AGENTS.md`) — только в submission-режиме.
    """
    if not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/"):
        raise SnapshotError("недопустимый путь в снимке: %r" % (path,))
    parts = path.split("/")
    for part in parts:
        if part in (".", "..") or part == ".git" or not NAME_RE.match(part):
            raise SnapshotError("опасное или неоднозначное имя пути: %r" % (path,))
    if len(parts) == 1:
        if parts[0] in files:
            return path
        raise SnapshotError("путь вне allowlist снимка: %r" % (path,))
    top = parts[0] if parts[0] in dirs else "/".join(parts[:2])
    if top not in dirs:
        raise SnapshotError("путь вне allowlist снимка: %r" % (path,))
    return path


def _is_within(path, parent):
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _private_dir(path):
    """Существующий/созданный каталог ровно 0700 нашего uid, не symlink; иначе — отказ.

    Существующий каталог с другими правами не переводится в 0700 молча: структуру создаёт
    lab-ctl, и несовпадение прав означает чужую/испорченную структуру.
    """
    if os.path.lexists(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("ожидался каталог, найден другой объект: %s" % path)
        if info.st_uid != os.geteuid():
            raise SnapshotError("каталог принадлежит другому пользователю: %s" % path)
        if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise SnapshotError("каталог должен иметь права %04o, найдено %04o: %s"
                                % (PRIVATE_MODE, stat.S_IMODE(info.st_mode), path))
        return
    os.mkdir(path, PRIVATE_MODE)


def _resolve_output_parent(output_parent, repo_real):
    parent = os.path.realpath(output_parent)
    if not os.path.isdir(parent):
        raise SnapshotError("output-parent не каталог: %s" % output_parent)
    if os.path.islink(output_parent):
        raise SnapshotError("output-parent — symlink, не принимается: %s" % output_parent)
    if _is_within(parent, repo_real):
        raise SnapshotError("output-parent внутри репозитория: %s" % parent)
    info = os.lstat(parent)
    if info.st_uid != os.geteuid():
        raise SnapshotError("output-parent принадлежит другому пользователю: %s" % parent)
    if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
        raise SnapshotError("output-parent должен иметь права %04o, найдено %04o: %s"
                            % (PRIVATE_MODE, stat.S_IMODE(info.st_mode), parent))
    return parent


def _validate_args(repo, assignment_id, sha, output_parent):
    if not ASSIGNMENT_RE.match(assignment_id or ""):
        raise SnapshotError("неверный assignment id: ожидается [A-Za-z0-9_-], 1-64 символа")
    if not SHA_RE.match(sha or ""):
        raise SnapshotError("неверный sha: ожидается полный 40-hex commit SHA, не ветка/тег")
    repo_real = os.path.realpath(repo or "")
    if not os.path.isdir(repo_real):
        raise SnapshotError("репозиторий не найден: %s" % repo)
    parent = _resolve_output_parent(output_parent, repo_real)
    return repo_real, parent


def _commit_object_id(repo, sha, env, timeout):
    """Один объект — commit; ветка/тег/дерево/блоб отказом."""
    kind = _run_git(repo, ["cat-file", "-t", sha], env, timeout).decode("ascii", "replace").strip()
    if kind != "commit":
        raise SnapshotError("объект %s не является commit (тип: %s)" % (sha, kind or "нет"))
    return sha


def _list_entries(repo, sha, env, limits, timeout, dirs=SOLUTION_PATHS, files=()):
    """Записи дерева снимка: только blob 100644/100755; symlink и gitlink — отказ."""
    raw = _run_git_bounded(repo, ["ls-tree", "-r", "-z", sha, "--"] + list(dirs) + list(files),
                           env, MAX_TREE_LIST_BYTES, timeout)
    entries = []
    seen = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            meta, path_raw = record.split(b"\t", 1)
            mode_b, kind_b, oid_b = meta.split(b" ")
        except ValueError:
            raise SnapshotError("непредвиденная запись git ls-tree")
        try:
            path = path_raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SnapshotError("имя файла решения не в UTF-8: отказ")
        path = _check_relative_path(path, dirs, files)
        mode = mode_b.decode("ascii")
        kind = kind_b.decode("ascii")
        oid = oid_b.decode("ascii")
        if mode == "120000":
            raise SnapshotError("symlink в решении не доставляется: %s" % path)
        if kind == "commit":
            raise SnapshotError("gitlink/submodule в решении не доставляется: %s" % path)
        if kind != "blob" or mode not in ("100644", "100755"):
            raise SnapshotError("неподдерживаемый тип записи дерева: %s (%s %s)" % (path, mode, kind))
        if not re.match(r"^[0-9a-f]{40,64}$", oid):
            raise SnapshotError("непредвиденный идентификатор объекта: %s" % path)
        key = path.casefold()
        if key in seen:
            raise SnapshotError("неоднозначные имена (регистр): %s и %s" % (seen[key], path))
        seen[key] = path
        entries.append((path, oid))
        if len(entries) > limits.max_files:
            raise SnapshotError("файлов решения больше предела (%d)" % limits.max_files)
    entries.sort()
    return entries


class _BlobReader:
    """Потоковое чтение блобов из одного процесса `git cat-file --batch` (без checkout).

    Запись запроса и чтение ответа идут через select с общим deadline: зависший git или
    отсутствующий объект не держат доверенный процесс. stderr не читается, поэтому pipe для него
    не создаётся (нет скрытого deadlock). POSIX/Linux — среда Trusted-хоста.
    """

    def __init__(self, repo, env, timeout):
        try:
            self._proc = subprocess.Popen(
                _git_cmd(repo, ["cat-file", "--batch"]), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, bufsize=0)
        except OSError as exc:
            raise SnapshotError("git cat-file не запустился: %s" % exc.strerror)
        self._timeout = timeout
        self._deadline = time.monotonic() + timeout
        self._stdin = self._proc.stdin.fileno()
        self._stdout = self._proc.stdout.fileno()
        self._buffer = b""
        self._eof = False
        self._closed = False

    def read(self, oid, max_bytes):
        try:
            self._send(oid.encode("ascii") + b"\n")
            header = self._read_line()
            if header is None:
                raise SnapshotError("объект отсутствует или не читается: отказ")
            parts = header.rstrip(b"\n").split(b" ")
            if len(parts) != 3:
                raise SnapshotError("объект отсутствует или не читается: отказ")
            kind, size_raw = parts[1], parts[2]
            if kind != b"blob":
                raise SnapshotError("объект дерева не blob: %s" % kind.decode("ascii", "replace"))
            try:
                size = int(size_raw)
            except ValueError:
                raise SnapshotError("непредвиденный размер объекта в git cat-file")
            if size < 0 or size > max_bytes:
                raise SnapshotError("файл больше предела (%d байт)" % max_bytes)
            data = self._read_exact(size)
            if self._read_exact(1) != b"\n":
                raise SnapshotError("повреждён поток git cat-file")
            return data
        except _PipeTimeout:
            raise SnapshotError("git cat-file не завершился за %g с" % self._timeout)
        except OSError as exc:
            raise SnapshotError("git cat-file прервался: %s" % exc.__class__.__name__)

    def _send(self, payload):
        view = memoryview(payload)
        while view:
            _, ready, _ = select.select([], [self._stdin], [], _remaining(self._deadline))
            if not ready:
                raise _PipeTimeout()
            view = view[os.write(self._stdin, view):]

    def _read_line(self):
        while b"\n" not in self._buffer:
            if len(self._buffer) > MAX_HEADER_BYTES:
                raise SnapshotError("непредвиденный ответ git cat-file")
            if not self._fill():
                return None
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line + b"\n"

    def _read_exact(self, size):
        while len(self._buffer) < size:
            if not self._fill():
                raise SnapshotError("git cat-file вернул меньше данных, чем размер объекта")
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def _fill(self):
        if self._eof:
            return False
        ready, _, _ = select.select([self._stdout], [], [], _remaining(self._deadline))
        if not ready:
            raise _PipeTimeout()
        chunk = os.read(self._stdout, READ_CHUNK)
        if not chunk:
            self._eof = True
            return False
        self._buffer += chunk
        return True

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        _terminate_git(self._proc)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _write_private(path, data):
    """Запись нового обычного файла 0600 без следования symlink и без перезаписи."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    if stat.S_IMODE(os.lstat(path).st_mode) != FILE_MODE:
        raise SnapshotError("не удалось выставить права %04o: %s"
                            % (FILE_MODE, os.path.basename(path)))


def _staging_dir(staging, directory):
    """Каталог staging 0700 по компонентам: os.makedirs задаёт mode только последнему."""
    current = staging
    for part in directory.split("/"):
        current = os.path.join(current, part)
        if not os.path.lexists(current):
            os.mkdir(current, PRIVATE_MODE)
            continue
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("каталог staging подменён: %s" % directory)
    return current


def _git_contents(repo, entries, limits, env, timeout):
    """Содержимое снимка по объектам commit: независимо от manifest и файлов на диске."""
    contents = []
    total = 0
    with _BlobReader(repo, env, timeout) as blobs:
        for path, oid in entries:
            data = blobs.read(oid, limits.max_file_bytes)
            total += len(data)
            if total > limits.max_total_bytes:
                raise SnapshotError("суммарный размер решения больше предела (%d байт)"
                                    % limits.max_total_bytes)
            contents.append((path, data))
    files = [{"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
             for path, data in contents]
    return contents, files, total


def _write_staging(staging, contents):
    """Материализация содержимого решения в staging; пути уже проверены по дереву."""
    for path, data in contents:
        _staging_dir(staging, os.path.dirname(path))
        _write_private(os.path.join(staging, path), data)


def _scan_snapshot(root):
    """Независимая сверка готового каталога: только 0700-каталоги/0600-обычные файлы."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        info = os.lstat(dirpath)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("каталог снимка подменён: %s" % dirpath)
        if stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise SnapshotError("каталог снимка с неверными правами: %s" % dirpath)
        for name in dirnames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise SnapshotError("symlink внутри снимка: %s" % name)
        for name in filenames:
            full = os.path.join(dirpath, name)
            file_info = os.lstat(full)
            if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
                raise SnapshotError("не обычный файл в снимке: %s" % name)
            if stat.S_IMODE(file_info.st_mode) != FILE_MODE:
                raise SnapshotError("файл снимка с неверными правами: %s" % name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            digest = hashlib.sha256()
            size = 0
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 16), b""):
                    digest.update(chunk)
                    size += len(chunk)
            found[rel] = (size, digest.hexdigest())
    return found


def _manifest_bytes(assignment_id, sha, files, total, kind=KIND_DEPLOYMENT):
    manifest = {
        "assignment_id": assignment_id,
        "commit": sha,
        "kind": kind,
        "files": files,
        "total_bytes": total,
        "total_files": len(files),
    }
    return (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _load_manifest(snapshot):
    path = os.path.join(snapshot, MANIFEST_NAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise SnapshotError("в существующем снимке нет manifest.json")
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_TREE_LIST_BYTES + 1)
    except OSError:
        raise SnapshotError("manifest.json существующего снимка не читается")
    if len(raw) > MAX_TREE_LIST_BYTES:
        raise SnapshotError("manifest.json существующего снимка слишком большой")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SnapshotError("manifest.json существующего снимка повреждён")
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), list):
        raise SnapshotError("manifest.json существующего снимка повреждён")
    return doc


def _verify_existing(snapshot, assignment_id, sha, files, total, kind=KIND_DEPLOYMENT):
    """Снимок принимается, только если manifest и файлы совпадают с объектами этого commit.

    Независимая сверка идёт с блобами текущего commit (`files`/`total`), а не с самосогласованным
    manifest: иначе согласованная подмена файла вместе с его записью в manifest выдала бы чужой
    код за снимок старого SHA.
    """
    if kind == KIND_SUBMISSION:
        allowed_dirs, allowed_files = SUBMISSION_DIRS, SUBMISSION_FILES
    elif kind == KIND_DEPLOYMENT:
        allowed_dirs, allowed_files = SOLUTION_PATHS, ()
    else:
        raise SnapshotError("неизвестный тип снимка")
    try:
        info = os.lstat(snapshot)
    except OSError:
        raise SnapshotError("destination исчез во время сверки: %s" % snapshot)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SnapshotError("destination существует и не является каталогом снимка: %s" % snapshot)
    doc = _load_manifest(snapshot)
    if doc.get("assignment_id") != assignment_id or doc.get("commit") != sha:
        raise SnapshotError("destination занят снимком другого задания/SHA: %s" % snapshot)
    if doc.get("kind", KIND_DEPLOYMENT) != kind:
        raise SnapshotError("destination занят снимком другого типа: %s" % snapshot)
    manifest = {}
    for item in doc["files"]:
        if not isinstance(item, dict):
            raise SnapshotError("manifest.json существующего снимка повреждён")
        path = _check_relative_path(item.get("path"), allowed_dirs, allowed_files)
        size = item.get("size")
        digest = item.get("sha256")
        if not isinstance(size, int) or isinstance(size, bool) or not isinstance(digest, str) or \
                not re.match(r"^[0-9a-f]{64}$", digest):
            raise SnapshotError("manifest.json существующего снимка повреждён")
        if path in manifest:
            raise SnapshotError("manifest.json существующего снимка повреждён")
        manifest[path] = (size, digest)
    expected = {item["path"]: (item["size"], item["sha256"]) for item in files}
    if manifest != expected:
        raise SnapshotError("manifest.json существующего снимка не совпадает с объектами commit")
    if doc.get("total_files") != len(files) or doc.get("total_bytes") != total:
        raise SnapshotError("manifest.json существующего снимка несогласован")
    actual = _scan_snapshot(snapshot)
    actual.pop(MANIFEST_NAME, None)
    if actual != expected:
        raise SnapshotError("существующий снимок повреждён или подменён: не готов, не перезаписываю")
    return doc


def _libc():
    """libc текущего процесса: нужен `renameat2`, которого нет в stdlib."""
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def _publish_snapshot(staging, snapshot):
    """Атомарно поставить готовый staging на место destination, не заменяя существующий каталог.

    POSIX `rename(2)` заменяет существующий ПУСТОЙ каталог, поэтому предварительной проверки
    `exists` недостаточно: отказ ядра даёт только `RENAME_NOREPLACE`. Существующий destination —
    `FileExistsError`; он не удаляется и не перетирается, вызывающий сверяет его с объектами
    commit. Система без `renameat2` — явный отказ, а не замена.
    """
    renameat2 = getattr(_libc(), "renameat2", None)
    if renameat2 is None:
        raise SnapshotError("публикация без перезаписи не поддерживается системой: нет renameat2")
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                          ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    if renameat2(_AT_FDCWD, os.fsencode(staging), _AT_FDCWD, os.fsencode(snapshot),
                 _RENAME_NOREPLACE) == 0:
        return
    code = ctypes.get_errno()
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        raise FileExistsError(code, os.strerror(code), snapshot)
    if code in (errno.ENOSYS, errno.EINVAL):
        raise SnapshotError("публикация без перезаписи не поддерживается системой: %s"
                            % os.strerror(code))
    raise SnapshotError("не удалось опубликовать снимок: %s" % os.strerror(code))


def create_snapshot(repo, assignment_id, sha, output_parent, limits=None, git_timeout=GIT_TIMEOUT,
                    dirs=SOLUTION_PATHS, files=(), kind=KIND_DEPLOYMENT):
    """Подготовить снимок; повтор того же задания/SHA безопасен, повреждённое не выдаётся готовым.

    `dirs`/`files`/`kind` различают deploy-снимок (по умолчанию, `SOLUTION_PATHS`) и
    submission-снимок сдачи (`SUBMISSION_DIRS` + `SUBMISSION_FILES`, `kind=submission`):
    deploy-allowlist при этом не ослабляется.
    """
    limits = limits or Limits()
    repo_real, parent = _validate_args(repo, assignment_id, sha, output_parent)
    tmp_home = tempfile.mkdtemp(prefix="solution-snapshot-git-")
    staging = None
    try:
        env = _git_env(tmp_home)
        _commit_object_id(repo_real, sha, env, git_timeout)
        entries = _list_entries(repo_real, sha, env, limits, git_timeout, dirs, files)
        contents, files, total = _git_contents(repo_real, entries, limits, env, git_timeout)
        assignment_dir = os.path.join(parent, assignment_id)
        _private_dir(assignment_dir)
        snapshot = os.path.join(assignment_dir, sha)
        if os.path.lexists(snapshot):
            doc = _verify_existing(snapshot, assignment_id, sha, files, total, kind)
            return {"destination": snapshot, "manifest": doc, "reused": True}
        staging = tempfile.mkdtemp(dir=assignment_dir, prefix=STAGING_PREFIX)
        os.chmod(staging, PRIVATE_MODE)
        _write_staging(staging, contents)
        scanned = _scan_snapshot(staging)
        expected = {item["path"]: (item["size"], item["sha256"]) for item in files}
        if scanned != expected:
            raise SnapshotError("staging не совпал с прочитанными объектами: публикация отменена")
        manifest_raw = _manifest_bytes(assignment_id, sha, files, total, kind)
        _write_private(os.path.join(staging, MANIFEST_NAME), manifest_raw)
        doc = json.loads(manifest_raw.decode("utf-8"))
        try:
            _publish_snapshot(staging, snapshot)
        except FileExistsError:
            # Параллельная подготовка успела занять destination: чужой каталог не перетираем и не
            # удаляем, принимаем только снимок, совпавший с объектами commit.
            doc = _verify_existing(snapshot, assignment_id, sha, files, total, kind)
            return {"destination": snapshot, "manifest": doc, "reused": True}
        staging = None
        return {"destination": snapshot, "manifest": doc, "reused": False}
    finally:
        if staging is not None and os.path.lexists(staging):
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(tmp_home, ignore_errors=True)


def create_submission_snapshot(repo, assignment_id, sha, output_parent, limits=None,
                               git_timeout=GIT_TIMEOUT):
    """Immutable снимок сдачи: решение + инертные материалы репозитория вне ВМ до stop/revoke.

    Отдельный явно ограниченный режим (`SUBMISSION_DIRS` + `SUBMISSION_FILES`): никогда не
    доставляется на ВМ и не исполняется, deploy-allowlist `SOLUTION_PATHS` остаётся прежним.
    """
    return create_snapshot(repo, assignment_id, sha, output_parent, limits=limits,
                           git_timeout=git_timeout, dirs=SUBMISSION_DIRS, files=SUBMISSION_FILES,
                           kind=KIND_SUBMISSION)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="solution_snapshot.py",
        description="Снимок каталогов решения (airflow/dags, dbt, bi) на точном commit SHA.")
    parser.add_argument("--repo", required=True, help="локальный bare/обычный Git mirror")
    parser.add_argument("--assignment-id", required=True, help="идентификатор задания")
    parser.add_argument("--sha", required=True, help="полный 40-hex commit SHA (не ветка/тег)")
    parser.add_argument("--output-parent", required=True,
                        help="защищённый каталог вне репозитория для снимков")
    args = parser.parse_args(argv)
    try:
        result = create_snapshot(args.repo, args.assignment_id, args.sha, args.output_parent)
    except SnapshotError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
