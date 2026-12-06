#!/usr/bin/env python3
"""Подготовка снимка решения задания на точном SHA из локального Git mirror (neral_platform#11).

Команда формирования закрытого каталога из поддерживаемых путей решения (`airflow/dags/`, `dbt/`,
`bi/`) для последующей доставки на ВМ задания. Mirror — недоверенный источник: код, hooks,
фильтры, submodules и checkout дерева не исполняются. Чтение только объектов Git (`ls-tree`
+ `cat-file --batch`), поэтому кандидатский `.gitattributes`/конфиг не влияет на байты снимка.
Сеть, Gitea и credentials — вне этой команды (блок интеграции деплоя).

Снимок: каталог `<output-parent>/<assignment_id>/<sha>/`, каталоги 0700, файлы 0600,
`manifest.json` с commit и относительными путями/размерами/sha256. Публикация — атомарное
переименование staging-каталога после полной проверки; ошибка не оставляет готовый снимок.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

ASSIGNMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Поддерживаемые верхние пути решения (body #11, lab/docs/architecture.md). BI дополнительно
# ограничивает `lab.sh bi-deploy`; здесь правило runtime не ослабляется и не дублируется.
SOLUTION_PATHS = ("airflow/dags", "dbt", "bi")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MANIFEST_NAME = "manifest.json"
STAGING_PREFIX = ".staging-"
# Лимиты те же, что для шаблона задания (gitea_api.MAX_TEMPLATE_*): malicious mirror не должен
# исчерпать диск/память ни списком дерева, ни блобами.
MAX_FILES = 2000
MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_TREE_LIST_BYTES = 4 * 1024 * 1024
GIT_TIMEOUT = 120


class SnapshotError(Exception):
    """Отказ подготовки; текст безопасен для печати (без содержимого файлов и адресов)."""


class Limits:
    """Явные пределы снимка; тесты задают меньшие значения."""

    def __init__(self, max_files=MAX_FILES, max_file_bytes=MAX_FILE_BYTES,
                 max_total_bytes=MAX_TOTAL_BYTES):
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes


def _git_env(tmp_home):
    """Окружение git без пользовательского/системного конфига и без GIT_DIR/фильтров извне."""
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
    }


def _git_cmd(repo, args):
    git = shutil.which("git")
    if not git:
        raise SnapshotError("системный git не найден")
    # --no-replace-objects: объекты платформенного mirror неподменяемы replace-ссылками mirror.
    return [git, "--no-replace-objects", "-C", repo] + list(args)


def _run_git(repo, args, env):
    try:
        proc = subprocess.run(_git_cmd(repo, args), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=GIT_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        raise SnapshotError("git %s не завершился за %s с" % (args[0], GIT_TIMEOUT))
    except OSError as exc:
        raise SnapshotError("git %s не запустился: %s" % (args[0], exc.strerror))
    if proc.returncode != 0:
        raise SnapshotError("git %s завершился с кодом %d" % (args[0], proc.returncode))
    return proc.stdout


def _run_git_bounded(repo, args, env, limit):
    """stdout git с жёстким пределом: большое дерево не читается целиком."""
    try:
        proc = subprocess.Popen(_git_cmd(repo, args), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        raise SnapshotError("git %s не запустился: %s" % (args[0], exc.strerror))
    try:
        out = proc.stdout.read(limit + 1)
        if len(out) > limit:
            raise SnapshotError("дерево решения больше предела списка (%d байт)" % limit)
        proc.stdout.close()
        proc.stderr.read()
        proc.stderr.close()
        returncode = proc.wait(timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise SnapshotError("git %s не завершился за %s с" % (args[0], GIT_TIMEOUT))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if returncode != 0:
        raise SnapshotError("git %s завершился с кодом %d" % (args[0], returncode))
    return out


def _check_relative_path(path):
    """Разрешённый относительный путь внутри allowlist или отказ (traversal, управляющие имена)."""
    if not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/"):
        raise SnapshotError("недопустимый путь в снимке: %r" % (path,))
    parts = path.split("/")
    if len(parts) < 2:
        raise SnapshotError("путь вне поддерживаемых каталогов: %r" % (path,))
    for part in parts:
        if part in (".", "..") or part == ".git" or not NAME_RE.match(part):
            raise SnapshotError("опасное или неоднозначное имя пути: %r" % (path,))
    top = "/".join(parts[:2]) if parts[0] == "airflow" else parts[0]
    if not any(top == allowed for allowed in SOLUTION_PATHS):
        raise SnapshotError("путь вне allowlist решения: %r" % (path,))
    return path


def _is_within(path, parent):
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _private_dir(path):
    """Существующий/созданный каталог 0700 нашего uid, не symlink; чужие права — отказ."""
    if os.path.lexists(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("ожидался каталог, найден другой объект: %s" % path)
        if info.st_uid != os.geteuid():
            raise SnapshotError("каталог принадлежит другому пользователю: %s" % path)
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise SnapshotError("каталог доступен на запись группе/другим: %s" % path)
        return
    os.mkdir(path, 0o700)


def _resolve_output_parent(output_parent, repo_real):
    parent = os.path.realpath(output_parent)
    if not os.path.isdir(parent):
        raise SnapshotError("output-parent не каталог: %s" % output_parent)
    if os.path.islink(output_parent):
        raise SnapshotError("output-parent — symlink, не принимается: %s" % output_parent)
    if _is_within(parent, repo_real):
        raise SnapshotError("output-parent внутри репозитория: %s" % parent)
    info = os.stat(parent)
    if info.st_uid != os.geteuid():
        raise SnapshotError("output-parent принадлежит другому пользователю: %s" % parent)
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise SnapshotError("output-parent доступен на запись группе/другим: %s" % parent)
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


def _commit_object_id(repo, sha, env):
    """Один объект — commit; ветка/тег/дерево/блоб отказом."""
    kind = _run_git(repo, ["cat-file", "-t", sha], env).decode("ascii", "replace").strip()
    if kind != "commit":
        raise SnapshotError("объект %s не является commit (тип: %s)" % (sha, kind or "нет"))
    return sha


def _list_entries(repo, sha, env, limits):
    """Записи дерева решений: только blob 100644/100755; symlink и gitlink — отказ."""
    raw = _run_git_bounded(repo, ["ls-tree", "-r", "-z", sha, "--"] + list(SOLUTION_PATHS),
                           env, MAX_TREE_LIST_BYTES)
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
        path = _check_relative_path(path)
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
    """Потоковое чтение блобов из одного процесса `git cat-file --batch` (без checkout)."""

    def __init__(self, repo, env):
        self._proc = subprocess.Popen(
            _git_cmd(repo, ["cat-file", "--batch"]), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        self._closed = False

    def read(self, oid, max_bytes):
        try:
            self._proc.stdin.write(oid.encode("ascii") + b"\n")
            self._proc.stdin.flush()
            header = self._proc.stdout.readline()
        except (BrokenPipeError, OSError) as exc:
            raise SnapshotError("git cat-file прервался: %s" % exc.__class__.__name__)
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
        if self._proc.stdout.read(1) != b"\n":
            raise SnapshotError("повреждён поток git cat-file")
        return data

    def _read_exact(self, size):
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self._proc.stdout.read(remaining)
            if not chunk:
                raise SnapshotError("git cat-file вернул меньше данных, чем размер объекта")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=GIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        if self._proc.stdout is not None:
            self._proc.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _write_private(path, data):
    """Запись нового обычного файла 0600 без следования symlink и без перезаписи."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    if stat.S_IMODE(os.lstat(path).st_mode) != 0o600:
        raise SnapshotError("не удалось выставить права 0600: %s" % os.path.basename(path))


def _staging_dir(staging, directory):
    """Каталог staging 0700 по компонентам: os.makedirs задаёт mode только последнему."""
    current = staging
    for part in directory.split("/"):
        current = os.path.join(current, part)
        if not os.path.lexists(current):
            os.mkdir(current, 0o700)
            continue
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("каталог staging подменён: %s" % directory)
    return current


def _build_staging(repo, staging, entries, limits, env):
    """Материализация блобов в staging; возвращает файлы манифеста и итоговые размеры."""
    files = []
    total = 0
    with _BlobReader(repo, env) as blobs:
        for path, oid in entries:
            _staging_dir(staging, os.path.dirname(path))
            data = blobs.read(oid, limits.max_file_bytes)
            total += len(data)
            if total > limits.max_total_bytes:
                raise SnapshotError("суммарный размер решения больше предела (%d байт)"
                                    % limits.max_total_bytes)
            _write_private(os.path.join(staging, path), data)
            files.append({"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    files.sort(key=lambda item: item["path"])
    return files, total


def _scan_snapshot(root):
    """Независимая сверка готового каталога: только 0700-каталоги/0600-обычные файлы."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        info = os.lstat(dirpath)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("каталог снимка подменён: %s" % dirpath)
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise SnapshotError("каталог снимка с неверными правами: %s" % dirpath)
        for name in dirnames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise SnapshotError("symlink внутри снимка: %s" % name)
        for name in filenames:
            full = os.path.join(dirpath, name)
            file_info = os.lstat(full)
            if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
                raise SnapshotError("не обычный файл в снимке: %s" % name)
            if stat.S_IMODE(file_info.st_mode) != 0o600:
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


def _manifest_bytes(assignment_id, sha, files, total):
    manifest = {
        "assignment_id": assignment_id,
        "commit": sha,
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


def _verify_existing(snapshot, assignment_id, sha, limits):
    """Существующий снимок принимается только при полном совпадении содержимого и прав."""
    info = os.lstat(snapshot)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SnapshotError("destination существует и не является каталогом снимка: %s" % snapshot)
    doc = _load_manifest(snapshot)
    if doc.get("assignment_id") != assignment_id or doc.get("commit") != sha:
        raise SnapshotError("destination занят снимком другого задания/SHA: %s" % snapshot)
    expected = {}
    total = 0
    for item in doc["files"]:
        if not isinstance(item, dict):
            raise SnapshotError("manifest.json существующего снимка повреждён")
        path = _check_relative_path(item.get("path"))
        size = item.get("size")
        digest = item.get("sha256")
        if not isinstance(size, int) or not isinstance(digest, str) or \
                not re.match(r"^[0-9a-f]{64}$", digest):
            raise SnapshotError("manifest.json существующего снимка повреждён")
        expected[path] = (size, digest)
        total += size
    if len(expected) > limits.max_files or total > limits.max_total_bytes:
        raise SnapshotError("существующий снимок превосходит текущие лимиты")
    actual = _scan_snapshot(snapshot)
    actual.pop(MANIFEST_NAME, None)
    if actual != expected:
        raise SnapshotError("существующий снимок повреждён или подменён: не готов, не перезаписываю")
    if doc.get("total_files") != len(expected) or doc.get("total_bytes") != total:
        raise SnapshotError("manifest.json существующего снимка несогласован")
    return doc


def create_snapshot(repo, assignment_id, sha, output_parent, limits=None):
    """Подготовить снимок; повтор того же задания/SHA безопасен, повреждённое не выдаётся готовым."""
    limits = limits or Limits()
    repo_real, parent = _validate_args(repo, assignment_id, sha, output_parent)
    tmp_home = tempfile.mkdtemp(prefix="solution-snapshot-git-")
    staging = None
    try:
        env = _git_env(tmp_home)
        _commit_object_id(repo_real, sha, env)
        entries = _list_entries(repo_real, sha, env, limits)
        assignment_dir = os.path.join(parent, assignment_id)
        _private_dir(assignment_dir)
        snapshot = os.path.join(assignment_dir, sha)
        if os.path.lexists(snapshot):
            doc = _verify_existing(snapshot, assignment_id, sha, limits)
            return {"destination": snapshot, "manifest": doc, "reused": True}
        staging = tempfile.mkdtemp(dir=assignment_dir, prefix=STAGING_PREFIX)
        os.chmod(staging, 0o700)
        files, total = _build_staging(repo_real, staging, entries, limits, env)
        scanned = _scan_snapshot(staging)
        expected = {item["path"]: (item["size"], item["sha256"]) for item in files}
        if scanned != expected:
            raise SnapshotError("staging не совпал с прочитанными объектами: публикация отменена")
        manifest_raw = _manifest_bytes(assignment_id, sha, files, total)
        _write_private(os.path.join(staging, MANIFEST_NAME), manifest_raw)
        doc = json.loads(manifest_raw.decode("utf-8"))
        try:
            os.rename(staging, snapshot)
        except OSError as exc:
            if not os.path.lexists(snapshot):
                raise SnapshotError("не удалось опубликовать снимок: %s" % (exc.strerror or "ошибка"))
            # Параллельная подготовка того же SHA: принимаем только полностью совпавший снимок.
            doc = _verify_existing(snapshot, assignment_id, sha, limits)
            return {"destination": snapshot, "manifest": doc, "reused": True}
        staging = None
        return {"destination": snapshot, "manifest": doc, "reused": False}
    finally:
        if staging is not None and os.path.lexists(staging):
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(tmp_home, ignore_errors=True)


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
