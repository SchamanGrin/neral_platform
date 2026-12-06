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
import unittest
from pathlib import Path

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

    def snapshot(self, sha, assignment=ASSIGNMENT, repo=None, limits=None):
        return solution_snapshot.create_snapshot(str(repo or self.repo.path), assignment, sha,
                                                 str(self.parent), limits=limits)

    def assert_refused(self, sha, pattern=None, assignment=ASSIGNMENT, repo=None, limits=None):
        with self.assertRaises(solution_snapshot.SnapshotError) as caught:
            self.snapshot(sha, assignment=assignment, repo=repo, limits=limits)
        if pattern:
            self.assertIn(pattern, str(caught.exception))
        assignment_dir = self.parent / assignment
        self.assertEqual(sorted(assignment_dir.glob(solution_snapshot.STAGING_PREFIX + "*")), [],
                         "отказ не должен оставлять staging")
        return caught.exception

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
        self.assertIn("доступен на запись", str(caught.exception))

        with self.assertRaises(solution_snapshot.SnapshotError):
            solution_snapshot.create_snapshot(str(self.repo.path), "bad/id", sha, str(self.parent))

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
