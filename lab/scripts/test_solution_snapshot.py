"""Локальные тесты подготовки снимка решения (stdlib unittest, системный git, временные репозитории).

Фикстуры — собственные inert-репозитории в temp; содержимое кандидата не исполняется.
Проверяется логика подготовки: точный SHA, allowlist, отказ symlink/gitlink/опасных имён,
права, идемпотентность, обнаружение повреждения, лимиты и защита от конфигурации mirror.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import solution_snapshot  # noqa: E402

ASSIGNMENT = "retail-demo"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": tempfile.gettempdir(),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "snapshot-test",
    "GIT_AUTHOR_EMAIL": "snapshot@example.test",
    "GIT_COMMITTER_NAME": "snapshot-test",
    "GIT_COMMITTER_EMAIL": "snapshot@example.test",
    "GIT_AUTHOR_DATE": "2024-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2024-01-01T00:00:00+0000",
}


def git(root, *args, input=None):
    proc = subprocess.run(["git", "-C", str(root)] + list(args), input=input,
                          capture_output=True, env=GIT_ENV)
    if proc.returncode != 0:
        raise AssertionError("git %s: %s" % (args[0], proc.stderr.decode("utf-8", "replace")))
    return proc.stdout


def git_text(root, *args, input=None):
    return git(root, *args, input=input).decode("ascii").strip()


FAKE_GIT = '''#!/usr/bin/env python3
"""Инертный fake git: проверяет deadline чтения pipe, к реальному mirror не обращается."""
import os
import sys
import time

MODE = {mode!r}
BLOB = b"a" * 40
args = sys.argv[1:]


def out(data):
    os.write(1, data)


if "cat-file" in args and "-t" in args:
    out(b"commit\\n")
elif "ls-tree" in args:
    if MODE == "hang-before-stdout":
        time.sleep(30)
    elif MODE == "flood-stderr-and-hang":
        for _ in range(8):
            os.write(2, b"e" * 65536)
        time.sleep(30)
    else:
        out(b"100644 blob " + BLOB + b"\\tdbt/m.sql\\x00")
elif "cat-file" in args:
    sys.stdin.readline()
    out(BLOB + b" blob 100\\n" + b"x" * 10)
    if MODE == "hang-mid-blob":
        time.sleep(30)
    out(b"x" * 90 + b"\\n")
else:
    sys.exit(4)
'''


def rewrite_manifest(manifest_path, dropped=()):
    """Пересчёт manifest по фактическим файлам: воспроизводит согласованную подмену снимка."""
    doc = json.loads(Path(manifest_path).read_text())
    files = []
    for item in doc["files"]:
        if item["path"] in dropped:
            continue
        data = (Path(manifest_path).parent / item["path"]).read_bytes()
        files.append({"path": item["path"], "size": len(data),
                      "sha256": hashlib.sha256(data).hexdigest()})
    doc["files"] = files
    doc["total_files"] = len(files)
    doc["total_bytes"] = sum(item["size"] for item in files)
    Path(manifest_path).write_bytes(
        (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))


class Repo:
    """Временный обычный репозиторий; коммиты только через git, без checkout чужого дерева."""

    def __init__(self, path):
        self.path = Path(path)
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.path)],
                       capture_output=True, env=GIT_ENV, check=True)

    def write(self, rel, data):
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return target

    def commit(self, message="commit"):
        git(self.path, "add", "-A", "--", ".")
        git(self.path, "commit", "-q", "--allow-empty", "-m", message)
        return self.head()

    def head(self):
        return git_text(self.path, "rev-parse", "HEAD")

    def commit_entries(self, entries, parent, message="entries"):
        """Коммит произвольных записей дерева: (mode, oid, path) — gitlink/symlink без checkout."""
        git(self.path, "read-tree", "--empty")
        payload = b"".join(b"%s %s\t%s\0" % (mode.encode(), oid.encode(), path.encode())
                           for mode, oid, path in entries)
        git(self.path, "update-index", "--add", "-z", "--index-info", input=payload)
        tree = git_text(self.path, "write-tree")
        return git_text(self.path, "commit-tree", tree, "-p", parent, "-m", message)

    def blob(self, data):
        return git_text(self.path, "hash-object", "-w", "--stdin", input=data)


class SnapshotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="snapshot-test-"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.parent = self.tmp / "out"
        self.parent.mkdir(mode=0o700)
        self.repo = Repo(self.tmp / "mirror")

    def snapshot(self, sha, assignment=ASSIGNMENT, repo=None, limits=None, git_timeout=None):
        kwargs = {} if git_timeout is None else {"git_timeout": git_timeout}
        return solution_snapshot.create_snapshot(str(repo or self.repo.path), assignment, sha,
                                                 str(self.parent), limits=limits, **kwargs)

    def assert_refused(self, sha, pattern=None, assignment=ASSIGNMENT, repo=None, limits=None):
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha, assignment=assignment, repo=repo, limits=limits)
        if pattern:
            self.assertIn(pattern, str(caught.exception))
        assignment_dir = self.parent / assignment
        self.assertEqual(sorted(assignment_dir.glob(solution_snapshot.STAGING_PREFIX + "*")), [],
                         "отказ не должен оставлять staging")
        return caught.exception

    def fake_git(self, mode):
        """PATH с инертным fake git: проверка deadline без реального mirror."""
        bindir = self.tmp / ("fake-bin-" + mode)
        bindir.mkdir(mode=0o700)
        script = bindir / "git"
        script.write_text(FAKE_GIT.format(mode=mode))
        script.chmod(0o700)
        return bindir

    # --- содержимое и allowlist -------------------------------------------------

    def test_exact_old_sha_delivers_only_solution_paths(self):
        self.repo.write("README.md", "readme\n")
        self.repo.write("docker-compose.yml", "services: {}\n")
        self.repo.write("Dockerfile", "FROM scratch\n")
        self.repo.write("airflow/dags/dag.py", "print('old')\n")
        self.repo.write("dbt/dbt_project.yml", "name: solution\n")
        old_sha = self.repo.commit("old")
        self.repo.write("airflow/dags/dag.py", "print('new')\n")
        new_sha = self.repo.commit("new")

        result = self.snapshot(old_sha)

        self.assertFalse(result["reused"])
        self.assertEqual(result["manifest"]["commit"], old_sha)
        dest = Path(result["destination"])
        self.assertEqual(dest.name, old_sha)
        self.assertEqual(dest.parent.name, ASSIGNMENT)
        self.assertEqual((dest / "airflow/dags/dag.py").read_text(), "print('old')\n")
        self.assertEqual(sorted(item["path"] for item in result["manifest"]["files"]),
                         ["airflow/dags/dag.py", "dbt/dbt_project.yml"])
        self.assertFalse((dest / "docker-compose.yml").exists())
        self.assertFalse((dest / "Dockerfile").exists())
        self.assertFalse((dest / "README.md").exists())
        self.assertNotEqual(old_sha, new_sha)

    def test_optional_components_may_be_absent(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        result = self.snapshot(sha)
        self.assertEqual([item["path"] for item in result["manifest"]["files"]], ["dbt/models/m.sql"])
        self.assertFalse((Path(result["destination"]) / "airflow").exists())
        self.assertFalse((Path(result["destination"]) / "bi").exists())

        empty_repo = Repo(self.tmp / "empty")
        empty_sha = empty_repo.commit()
        empty = solution_snapshot.create_snapshot(str(empty_repo.path), "empty-1", empty_sha,
                                                  str(self.parent))
        self.assertEqual(empty["manifest"]["files"], [])
        self.assertTrue((Path(empty["destination"]) / "manifest.json").is_file())

    def test_submission_snapshot_includes_inert_materials_and_keeps_deploy_allowlist(self):
        self.repo.write("README.md", "readme\n")
        self.repo.write("AGENTS.md", "agents\n")
        self.repo.write("docs/raw.md", "raw\n")
        self.repo.write("sql/analysis.sql", "select 1\n")
        self.repo.write(".agents/skills/bi/SKILL.md", "skill\n")
        self.repo.write("bi/api/main.py", "app = None\n")
        self.repo.write("dbt/models/m.sql", "select 1\n")
        self.repo.write("docker-compose.yml", "services: {}\n")
        self.repo.write(".gitignore", "*.env\n")
        sha = self.repo.commit()
        sub_parent = self.tmp / "sub"
        sub_parent.mkdir(mode=0o700)
        deploy_parent = self.tmp / "deploy"
        deploy_parent.mkdir(mode=0o700)

        submission = solution_snapshot.create_submission_snapshot(
            str(self.repo.path), ASSIGNMENT, sha, str(sub_parent))
        self.assertEqual(submission["manifest"]["kind"], solution_snapshot.KIND_SUBMISSION)
        self.assertEqual(sorted(item["path"] for item in submission["manifest"]["files"]),
                         [".agents/skills/bi/SKILL.md", "AGENTS.md", "README.md",
                          "bi/api/main.py", "dbt/models/m.sql", "docs/raw.md",
                          "sql/analysis.sql"])
        self.assertFalse((Path(submission["destination"]) / "docker-compose.yml").exists())

        deploy = solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha,
                                                   str(deploy_parent))
        self.assertEqual(deploy["manifest"]["kind"], solution_snapshot.KIND_DEPLOYMENT)
        self.assertEqual(sorted(item["path"] for item in deploy["manifest"]["files"]),
                         ["bi/api/main.py", "dbt/models/m.sql"])

    def test_submission_snapshot_is_not_reused_as_deploy_snapshot(self):
        self.repo.write("bi/api/main.py", "app = None\n")
        self.repo.write("README.md", "readme\n")
        sha = self.repo.commit()
        solution_snapshot.create_submission_snapshot(str(self.repo.path), ASSIGNMENT, sha,
                                                     str(self.parent))
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha,
                                              str(self.parent))
        self.assertIn("другого типа", str(caught.exception))

    def test_submission_reuse_refuses_kind_and_foreign_paths(self):
        self.repo.write("README.md", "readme\n")
        self.repo.write("docs/method.md", "method\n")
        sha = self.repo.commit()
        result = solution_snapshot.create_submission_snapshot(
            str(self.repo.path), ASSIGNMENT, sha, str(self.parent))
        manifest_path = Path(result["destination"]) / solution_snapshot.MANIFEST_NAME
        original = manifest_path.read_bytes()
        for kind in (solution_snapshot.KIND_DEPLOYMENT, "unknown"):
            with self.subTest(kind=kind):
                document = json.loads(original)
                document["kind"] = kind
                manifest_path.write_text(json.dumps(document))
                with self.assertRaises(solution_snapshot.SnapshotError):
                    solution_snapshot.create_submission_snapshot(
                        str(self.repo.path), ASSIGNMENT, sha, str(self.parent))
        for path in ("Dockerfile", "../README.md", ".git/config", "private/key.txt"):
            with self.subTest(path=path):
                document = json.loads(original)
                document["files"][0]["path"] = path
                manifest_path.write_text(json.dumps(document))
                with self.assertRaises(solution_snapshot.SnapshotError):
                    solution_snapshot.create_submission_snapshot(
                        str(self.repo.path), ASSIGNMENT, sha, str(self.parent))
        manifest_path.write_bytes(original)
        with self.assertRaises(solution_snapshot.SnapshotError):
            solution_snapshot._verify_existing(result["destination"], ASSIGNMENT, sha,
                                               result["manifest"]["files"],
                                               result["manifest"]["total_bytes"], kind="unknown")

    def test_bare_mirror_is_supported(self):
        self.repo.write("bi/api/main.py", "app = None\n")
        sha = self.repo.commit()
        bare = self.tmp / "mirror.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.repo.path), str(bare))
        result = solution_snapshot.create_snapshot(str(bare), ASSIGNMENT, sha, str(self.parent))
        self.assertEqual([item["path"] for item in result["manifest"]["files"]], ["bi/api/main.py"])

    def test_rejects_symlink_in_solution(self):
        self.repo.write("dbt/model.sql", "select 1\n")
        os.symlink("model.sql", self.repo.path / "dbt/link.sql")
        sha = self.repo.commit()
        self.assert_refused(sha, "symlink")
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())

    def test_rejects_gitlink_in_solution(self):
        self.repo.write("dbt/model.sql", "select 1\n")
        base = self.repo.commit()
        gitlink_sha = self.repo.commit_entries([("160000", base, "dbt/sub")], base)
        self.assert_refused(gitlink_sha, "gitlink")

    def test_rejects_unsafe_or_ambiguous_names(self):
        cases = {
            "newline": "dbt/bad\nname.sql",
            "format": "dbt/bad\u202ename.sql",
        }
        for name, rel in cases.items():
            with self.subTest(name=name):
                repo = Repo(self.tmp / ("repo-" + name))
                try:
                    repo.write(rel, "select 1\n")
                    sha = repo.commit()
                    with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                        solution_snapshot.create_snapshot(str(repo.path), ASSIGNMENT, sha,
                                                          str(self.parent))
                    self.assertIn("имя пути", str(caught.exception))
                finally:
                    shutil.rmtree(repo.path, ignore_errors=True)

        collapse = Repo(self.tmp / "repo-collapse")
        collapse.write("dbt/A.sql", "select 1\n")
        collapse.write("dbt/a.sql", "select 2\n")
        sha = collapse.commit()
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            solution_snapshot.create_snapshot(str(collapse.path), ASSIGNMENT, sha, str(self.parent))
        self.assertIn("неоднозначные имена", str(caught.exception))

    def test_marks_and_manifest_are_private(self):
        self.repo.write("airflow/dags/dag.py", "print('x')\n")
        self.repo.write("dbt/models/m.sql", b"select 1;\r\n\x00\n")
        sha = self.repo.commit()
        result = self.snapshot(sha)
        dest = Path(result["destination"])

        for path in dest.rglob("*"):
            info = path.lstat()
            self.assertFalse(stat.S_ISLNK(info.st_mode), path)
            expected = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
            self.assertEqual(stat.S_IMODE(info.st_mode), expected, path)

        manifest_path = dest / "manifest.json"
        self.assertEqual(stat.S_IMODE(manifest_path.lstat().st_mode), 0o600)
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest, result["manifest"])
        by_path = {item["path"]: item for item in manifest["files"]}
        raw = (dest / "dbt/models/m.sql").read_bytes()
        self.assertEqual(by_path["dbt/models/m.sql"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(by_path["dbt/models/m.sql"]["size"], len(raw))
        dumped = manifest_path.read_text()
        self.assertNotIn(str(self.tmp), dumped)
        self.assertNotIn(str(self.repo.path), dumped)

    # --- идемпотентность и повреждение -------------------------------------------

    def test_repeat_same_sha_is_safe_and_damage_is_detected(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        first = self.snapshot(sha)
        second = self.snapshot(sha)
        self.assertTrue(second["reused"])
        self.assertEqual(first["destination"], second["destination"])
        dest = Path(first["destination"])
        model = dest / "dbt/models/m.sql"

        damage = {
            "changed": lambda: model.write_bytes(b"select 2\n"),
            "removed": lambda: model.unlink(),
            "extra": lambda: (dest / "dbt/extra.sql").write_text("select 3\n"),
            "manifest": lambda: (dest / "manifest.json").write_text("{}\n"),
        }
        for name, mutate in damage.items():
            with self.subTest(name=name):
                if dest.exists():
                    shutil.rmtree(dest)
                self.snapshot(sha)
                mutate()
                with self.assertRaises(solution_snapshot.SnapshotError):
                    self.snapshot(sha)
                self.assertTrue(dest.exists(), "повреждённый снимок не удаляется и не выдаётся готовым")

    def test_reused_snapshot_is_verified_against_commit_not_manifest(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        dest = Path(self.snapshot(sha)["destination"])
        model = dest / "dbt/models/m.sql"
        manifest_path = dest / "manifest.json"

        model.write_bytes(b"select 999\n")
        rewrite_manifest(manifest_path)
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha)
        self.assertIn("объектами commit", str(caught.exception))
        self.assertTrue(dest.exists(), "подменённый снимок не удаляется и не выдаётся готовым")

        shutil.rmtree(dest)
        self.snapshot(sha)
        model.unlink()
        rewrite_manifest(manifest_path, dropped=("dbt/models/m.sql",))
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha)
        self.assertIn("объектами commit", str(caught.exception))

    def test_publish_never_replaces_existing_directory(self):
        """renameat2(RENAME_NOREPLACE): существующий пустой каталог не заменяется (POSIX rename — заменял)."""
        staging = self.parent / "staging"
        staging.mkdir(mode=0o700)
        (staging / "file.txt").write_text("ours\n")
        dest = self.parent / "dest"
        dest.mkdir(mode=0o700)

        with self.assertRaises(FileExistsError):
            solution_snapshot._publish_snapshot(str(staging), str(dest))
        self.assertEqual(list(dest.iterdir()), [], "чужой пустой каталог не перетирается")
        self.assertTrue((staging / "file.txt").is_file(), "staging отказом не тронут")

        dest.rmdir()
        solution_snapshot._publish_snapshot(str(staging), str(dest))
        self.assertEqual((dest / "file.txt").read_text(), "ours\n")

    def test_publish_without_renameat2_is_explicit_refusal(self):
        staging = self.parent / "staging"
        staging.mkdir(mode=0o700)
        dest = self.parent / "dest"
        with mock.patch.object(solution_snapshot, "_libc", return_value=object()):
            with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                solution_snapshot._publish_snapshot(str(staging), str(dest))
        self.assertIn("renameat2", str(caught.exception))
        self.assertFalse(dest.exists(), "без атомарной публикации снимок не выдаётся")

    def test_concurrent_publication_of_same_commit_is_reused(self):
        """Destination появляется между проверкой существования и публикацией: принимается после сверки."""
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        dest = self.parent / ASSIGNMENT / sha
        real_publish = solution_snapshot._publish_snapshot
        published = []

        def concurrent(src, dst):
            published.append(str(dst))
            real_publish(src, dst)
            raise FileExistsError(17, "File exists", str(dst))

        with mock.patch.object(solution_snapshot, "_publish_snapshot", side_effect=concurrent):
            result = self.snapshot(sha)

        self.assertEqual(published, [str(dest)], "путь публикации должен быть вызван")
        self.assertTrue(result["reused"])
        self.assertEqual(result["manifest"]["commit"], sha)
        self.assertEqual((dest / "dbt/models/m.sql").read_text(), "select 1\n")

    def test_concurrent_substituted_snapshot_is_refused(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        dest = self.parent / ASSIGNMENT / sha
        real_publish = solution_snapshot._publish_snapshot
        published = []

        def concurrent(src, dst):
            published.append(str(dst))
            real_publish(src, dst)
            (Path(dst) / "dbt/models/m.sql").write_bytes(b"select 999\n")
            rewrite_manifest(Path(dst) / "manifest.json")
            raise FileExistsError(17, "File exists", str(dst))

        with mock.patch.object(solution_snapshot, "_publish_snapshot", side_effect=concurrent):
            with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                self.snapshot(sha)

        self.assertEqual(published, [str(dest)], "путь публикации должен быть вызван")
        self.assertIn("объектами commit", str(caught.exception))
        self.assertTrue(dest.exists(), "подменённый destination не удаляется и не выдаётся готовым")

    def test_concurrent_foreign_empty_directory_is_not_replaced(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        dest = self.parent / ASSIGNMENT / sha
        published = []

        def concurrent(src, dst):
            published.append(str(dst))
            os.mkdir(dst, 0o700)
            raise FileExistsError(17, "File exists", str(dst))

        with mock.patch.object(solution_snapshot, "_publish_snapshot", side_effect=concurrent):
            with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                self.snapshot(sha)

        self.assertEqual(published, [str(dest)], "путь публикации должен быть вызван")
        self.assertIn("manifest.json", str(caught.exception))
        self.assertTrue(dest.is_dir(), "чужой каталог сохраняется")
        self.assertEqual(list(dest.iterdir()), [], "чужой каталог не наполняется и не удаляется")
        self.assertEqual(
            sorted((self.parent / ASSIGNMENT).glob(solution_snapshot.STAGING_PREFIX + "*")), [],
            "staging после отказа удалён")

    def test_foreign_empty_directory_before_run_is_refused(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        assignment_dir = self.parent / ASSIGNMENT
        assignment_dir.mkdir(mode=0o700)
        foreign = assignment_dir / sha
        foreign.mkdir(mode=0o700)

        self.assert_refused(sha, "manifest.json")
        self.assertTrue(foreign.is_dir())
        self.assertEqual(list(foreign.iterdir()), [])

    def test_foreign_destination_is_not_overwritten(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        (self.parent / ASSIGNMENT).mkdir(mode=0o700)
        foreign = self.parent / ASSIGNMENT / sha
        foreign.mkdir(mode=0o700)
        os.chmod(foreign, 0o700)
        marker = foreign / "foreign.txt"
        marker.write_text("not ours\n")
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha)
        self.assertIn("manifest", str(caught.exception))
        self.assertEqual(marker.read_text(), "not ours\n")

    def test_symlinked_destination_refused(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        (self.parent / ASSIGNMENT).mkdir(mode=0o700)
        outside = self.tmp / "outside"
        outside.mkdir(mode=0o700)
        os.symlink(outside, self.parent / ASSIGNMENT / sha)
        with self.assertRaises(solution_snapshot.SnapshotError):
            self.snapshot(sha)
        self.assertEqual(list(outside.iterdir()), [])

    # --- защита от конфигурации и хуков mirror ------------------------------------

    def test_untrusted_repo_config_and_hooks_are_not_executed(self):
        marker = self.tmp / "executed.marker"
        script = self.tmp / "evil.sh"
        script.write_text("#!/bin/sh\ntouch %s\ncat\n" % marker)
        os.chmod(script, 0o700)
        self.repo.write(".gitattributes", "* filter=evil\n")
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        git(self.repo.path, "config", "filter.evil.smudge", str(script))
        git(self.repo.path, "config", "filter.evil.clean", str(script))
        hooks = self.repo.path / ".git/hooks"
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\ntouch %s\n" % marker)
        os.chmod(hook, 0o700)

        result = self.snapshot(sha)

        self.assertFalse(marker.exists(), "конфиг/hooks mirror не должны исполняться")
        delivered = (Path(result["destination"]) / "dbt/models/m.sql").read_text()
        self.assertEqual(delivered, "select 1\n")

    def test_missing_object_is_not_lazy_fetched_from_repo_config(self):
        """Promisor-remote в repo-local config не получает неявной загрузки отсутствующего объекта."""
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        oid = git_text(self.repo.path, "rev-parse", "HEAD:dbt/models/m.sql")
        git(self.repo.path, "config", "uploadpack.allowFilter", "true")

        # Контроль: без защиты lazy fetch из этого promisor-remote действительно читает объект
        # (транспорт file:// локальный, сети нет).
        control = self.tmp / "control-clone"
        git(self.tmp, "clone", "-q", "--no-checkout", "--filter=blob:none",
            "file://" + str(self.repo.path), str(control))
        self.assertEqual(git_text(control, "cat-file", "-p", oid), "select 1")

        mirror = self.tmp / "promisor-clone"
        git(self.tmp, "clone", "-q", "--no-checkout", "--filter=blob:none",
            "file://" + str(self.repo.path), str(mirror))
        self.assert_refused(sha, "объект отсутствует", repo=mirror)
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())
        present = git_text(mirror, "cat-file", "--batch-check", "--batch-all-objects")
        self.assertNotIn(oid, present, "отсутствующий объект не должен быть загружен")

    # --- deadline подпроцессов git ------------------------------------------------

    def test_hung_git_is_bounded_by_deadline(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        cases = {
            "hang-before-stdout": "ls-tree",
            "flood-stderr-and-hang": "ls-tree",
            "hang-mid-blob": "cat-file",
        }
        for mode, marker in cases.items():
            with self.subTest(mode=mode):
                bindir = self.fake_git(mode)
                started = time.monotonic()
                with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ["PATH"]}):
                    with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                        self.snapshot(sha, git_timeout=0.3)
                elapsed = time.monotonic() - started
                self.assertIn("не завершился", str(caught.exception))
                self.assertIn(marker, str(caught.exception))
                self.assertLess(elapsed, 15, "зависший git должен быть оборван deadline")
                self.assertFalse((self.parent / ASSIGNMENT / sha).exists())
                self.assertEqual(list((self.parent / ASSIGNMENT).glob(".staging-*")), [])

    def test_fake_git_control_reaches_publish(self):
        """Контроль: тот же fake без зависания доводит подготовку до публикации."""
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        bindir = self.fake_git("ok")
        with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ["PATH"]}):
            result = self.snapshot(sha, git_timeout=5)
        self.assertFalse(result["reused"])
        self.assertEqual([item["path"] for item in result["manifest"]["files"]], ["dbt/m.sql"])
        data = (Path(result["destination"]) / "dbt/m.sql").read_bytes()
        self.assertEqual(data, b"x" * 100)
        self.assertEqual(result["manifest"]["files"][0]["sha256"], hashlib.sha256(data).hexdigest())

    # --- лимиты ----------------------------------------------------------------

    def test_limits_stop_large_or_numerous_files(self):
        for index in range(3):
            self.repo.write("dbt/models/m%d.sql" % index, "select %d\n" % index)
        sha = self.repo.commit()
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha, limits=solution_snapshot.Limits(max_files=2))
        self.assertIn("предела", str(caught.exception))
        with self.assertRaises(solution_snapshot.SnapshotError):
            self.snapshot(sha, limits=solution_snapshot.Limits(max_file_bytes=5))
        with self.assertRaises(solution_snapshot.SnapshotError):
            self.snapshot(sha, limits=solution_snapshot.Limits(max_total_bytes=12))
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())

    # --- входные данные --------------------------------------------------------

    def test_rejects_branch_tag_or_wrong_object_instead_of_sha(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        git(self.repo.path, "tag", "v1", sha)
        for value in ("main", "v1", sha[:-1], sha.upper(), "z" * 40):
            with self.subTest(sha=value):
                with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                    self.snapshot(value)
                self.assertIn("sha", str(caught.exception))
        blob = self.repo.blob(b"select 1\n")
        self.assert_refused(blob, "не является commit")
        tree = git_text(self.repo.path, "rev-parse", "HEAD^{tree}")
        self.assert_refused(tree, "не является commit")
        self.assert_refused("0" * 40)

    def test_rejects_insecure_output_parent(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        inside = self.repo.path / "out"
        inside.mkdir(mode=0o700)
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha, str(inside))
        self.assertIn("внутри репозитория", str(caught.exception))

        link = self.tmp / "out-link"
        os.symlink(self.parent, link)
        with self.assertRaises(solution_snapshot.SnapshotError):
            solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha, str(link))

        open_dir = self.tmp / "out-open"
        open_dir.mkdir()
        os.chmod(open_dir, 0o777)
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha, str(open_dir))
        self.assertIn("права 0700", str(caught.exception))

        with self.assertRaises(solution_snapshot.SnapshotError):
            solution_snapshot.create_snapshot(str(self.repo.path), "bad/id", sha, str(self.parent))

    def test_existing_directories_must_be_exactly_0700(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()

        for mode in (0o755, 0o750):
            with self.subTest(mode=oct(mode)):
                loose = self.tmp / ("out-" + oct(mode)[2:])
                loose.mkdir()
                os.chmod(loose, mode)
                with self.assertRaises(solution_snapshot.SnapshotError) as caught:
                    solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, sha,
                                                      str(loose))
                self.assertIn("права 0700", str(caught.exception))
                self.assertEqual(stat.S_IMODE(loose.lstat().st_mode), mode,
                                 "права существующего каталога не меняются молча")
                self.assertEqual(list(loose.iterdir()), [])

        assignment_dir = self.parent / ASSIGNMENT
        assignment_dir.mkdir(mode=0o755)
        os.chmod(assignment_dir, 0o755)
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha)
        self.assertIn("права 0700", str(caught.exception))
        self.assertEqual(stat.S_IMODE(assignment_dir.lstat().st_mode), 0o755)
        self.assertEqual(list(assignment_dir.iterdir()), [])

    def test_cli_reports_refusal_without_publishing(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        self.repo.commit()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = solution_snapshot.main([
                "--repo", str(self.repo.path), "--assignment-id", ASSIGNMENT,
                "--sha", "main", "--output-parent", str(self.parent)])
        self.assertEqual(code, 2)
        self.assertIn("отказ", stderr.getvalue())
        self.assertFalse((self.parent / ASSIGNMENT).exists())

    def test_cli_prints_destination_and_manifest(self):
        self.repo.write("dbt/models/m.sql", "select 1\n")
        sha = self.repo.commit()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = solution_snapshot.main([
                "--repo", str(self.repo.path), "--assignment-id", ASSIGNMENT,
                "--sha", sha, "--output-parent", str(self.parent)])
        self.assertEqual(code, 0)
        printed = json.loads(stdout.getvalue())
        self.assertEqual(printed["manifest"]["commit"], sha)
        self.assertEqual(printed["destination"], str(self.parent / ASSIGNMENT / sha))
        self.assertEqual([item["path"] for item in printed["manifest"]["files"]],
                         ["dbt/models/m.sql"])


if __name__ == "__main__":
    unittest.main()
