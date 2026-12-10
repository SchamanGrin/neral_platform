"""Локальные тесты идемпотентной установки платформенных файлов (stdlib unittest, temp-FS).

Настоящие системные пути, `/etc`, sudo, visudo, docker, SSH и ВМ не затрагиваются: установка идёт
во временный корень (`prefix`), владельцы — текущий euid/egid, visudo — инертный fake-скрипт.
Проверяются layout/права/идемпотентность, сохранность существующих state/bind-данных, отказы на
symlink/чужих объектах и точная строка sudoers.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import install_runtime  # noqa: E402

SYSTEM_DIRS = ("opt", "usr/local/lib", "etc/sudoers.d", "srv")
FAKE_VISUDO = '''#!/usr/bin/env python3
import json, os, stat, sys

log = %(log)r
content = None
mode = None
if len(sys.argv) == 3 and sys.argv[1] == "-cf":
    path = sys.argv[2]
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    with open(path, encoding="utf-8") as handle:
        content = handle.read()
with open(log, "w", encoding="utf-8") as handle:
    json.dump({"argv": sys.argv[1:], "content": content, "mode": mode}, handle)
sys.exit(%(exit_code)d)
'''


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="install-runtime-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.prefix = os.path.join(self.tmp, "root")
        self.source = os.path.join(self.tmp, "checkout")
        self.owner = (os.geteuid(), os.getegid())
        for rel in SYSTEM_DIRS:
            path = os.path.join(self.prefix, rel)
            os.makedirs(path, exist_ok=True)
            current = path
            while current != self.prefix:
                os.chmod(current, 0o755)
                current = os.path.dirname(current)
        os.chmod(self.prefix, 0o700)
        for rel, _absolute, _mode in install_runtime.PLATFORM_FILES:
            self.write_source(rel, "inert platform file %s\n" % rel)
        self.visudo_log = os.path.join(self.tmp, "visudo.log")
        self.visudo = self.make_visudo()

    def write_source(self, rel, text):
        path = os.path.join(self.source, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(text.encode("utf-8") if isinstance(text, str) else text)

    def make_visudo(self, exit_code=0):
        path = os.path.join(self.tmp, "visudo")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(FAKE_VISUDO % {"log": self.visudo_log, "exit_code": exit_code})
        os.chmod(path, 0o700)
        return path

    def visudo_call(self):
        if not os.path.exists(self.visudo_log):
            return None
        with open(self.visudo_log, encoding="utf-8") as handle:
            return json.load(handle)

    def dest(self, absolute):
        return os.path.join(self.prefix, absolute.lstrip("/"))

    def info(self, absolute):
        return os.lstat(self.dest(absolute))

    def install(self, source_root=None, **kwargs):
        kwargs.setdefault("bind_owners", {"dags": self.owner, "dbt": self.owner})
        return install_runtime.install(
            source_root=source_root or self.source, prefix=self.prefix,
            platform_uid=self.owner[0], platform_gid=self.owner[1],
            visudo=kwargs.pop("visudo", self.visudo), **kwargs)

    def assert_mode(self, absolute, mode):
        self.assertTrue(os.path.lexists(self.dest(absolute)), absolute)
        self.assertEqual(stat.S_IMODE(self.info(absolute).st_mode), mode, absolute)

    def test_first_install_layout_modes_and_sudoers(self):
        result = self.install()
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["sudoers"], "changed")
        for rel, absolute, mode in install_runtime.PLATFORM_FILES:
            with open(os.path.join(self.source, rel), "rb") as handle:
                expected = handle.read()
            with open(self.dest(absolute), "rb") as handle:
                self.assertEqual(handle.read(), expected, absolute)
            self.assert_mode(absolute, mode)
        for absolute in (install_runtime.RUNTIME_ROOT, install_runtime.GEN_ROOT,
                         install_runtime.SCRIPTS_ROOT, install_runtime.LIB_ROOT,
                         install_runtime.RELEASE_ROOT, install_runtime.DEPLOY_STATE_ROOT,
                         "/srv/lab"):
            self.assert_mode(absolute, 0o700)
            self.assertEqual(self.info(absolute).st_uid, self.owner[0])
        self.assert_mode(install_runtime.WORK_ROOT, 0o755)
        for component, (path, _uid, _gid) in install_runtime.BIND_DIRS.items():
            self.assert_mode(path, 0o755)
            self.assertEqual(self.info(path).st_uid, self.owner[0], component)
        self.assert_mode(install_runtime.SUDOERS_PATH, 0o440)
        with open(self.dest(install_runtime.SUDOERS_PATH), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), install_runtime.SUDOERS_CONTENT)
        call = self.visudo_call()
        self.assertIsNotNone(call)
        self.assertEqual(call["argv"][0], "-cf")
        self.assertEqual(os.path.dirname(call["argv"][1]),
                         os.path.dirname(self.dest(install_runtime.SUDOERS_PATH)))
        self.assertEqual(call["content"], install_runtime.SUDOERS_CONTENT)
        self.assertEqual(call["mode"], 0o600)

    def test_repeat_is_noop_and_does_not_rewrite_files(self):
        self.install()
        os.unlink(self.visudo_log)
        snapshots = {}
        for _rel, absolute, _mode in install_runtime.PLATFORM_FILES:
            info = self.info(absolute)
            snapshots[absolute] = (info.st_ino, info.st_mtime_ns)
        sudoers_info = self.info(install_runtime.SUDOERS_PATH)
        result = self.install()
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["created_dirs"], [])
        self.assertEqual(result["sudoers"], "unchanged")
        for absolute, expected in snapshots.items():
            info = self.info(absolute)
            self.assertEqual((info.st_ino, info.st_mtime_ns), expected, absolute)
        after = self.info(install_runtime.SUDOERS_PATH)
        self.assertEqual((after.st_ino, after.st_mtime_ns),
                         (sudoers_info.st_ino, sudoers_info.st_mtime_ns))
        self.assertIsNone(self.visudo_call())

    def test_changed_platform_file_is_replaced_and_others_kept(self):
        self.install()
        before = self.info(install_runtime.RUNTIME_ROOT + "/compose.yml")
        self.write_source("lab/runtime/lab.sh", "#!/usr/bin/env bash\necho changed\n")
        result = self.install()
        self.assertEqual(result["changed"], ["/opt/neral/lab/runtime/lab.sh"])
        with open(self.dest("/opt/neral/lab/runtime/lab.sh"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "#!/usr/bin/env bash\necho changed\n")
        self.assert_mode("/opt/neral/lab/runtime/lab.sh", 0o755)
        after = self.info(install_runtime.RUNTIME_ROOT + "/compose.yml")
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_existing_state_and_bind_content_is_preserved(self):
        lab_root = os.path.join(self.prefix, "srv", "lab")
        os.makedirs(lab_root, exist_ok=True)
        os.chmod(lab_root, 0o700)
        for rel, mode in (("release", 0o700), ("deploy-state", 0o700), ("work", 0o755),
                          ("work/dags", 0o755)):
            path = os.path.join(lab_root, rel)
            os.makedirs(path, exist_ok=True)
            os.chmod(path, mode)
        for rel in ("release/assignment/current/etl.py", "deploy-state/assignment/deploy.json",
                    "work/dags/etl.py"):
            path = os.path.join(lab_root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("existing platform state, not touched\n")
        before = {rel: os.lstat(os.path.join(self.prefix, "srv", "lab", rel)).st_mtime_ns
                  for rel in ("release/assignment/current/etl.py",
                              "deploy-state/assignment/deploy.json", "work/dags/etl.py")}
        self.install()
        for rel, mtime in before.items():
            path = os.path.join(self.prefix, "srv", "lab", rel)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "existing platform state, not touched\n")
            self.assertEqual(os.lstat(path).st_mtime_ns, mtime)

    def test_symlink_in_source_is_refused_before_writes(self):
        target = os.path.join(self.source, "lab/runtime/lab.sh")
        os.unlink(target)
        os.symlink(os.path.join(self.source, "lab/runtime/compose.yml"), target)
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertFalse(os.path.lexists(self.dest("/opt/neral")))

    def test_symlink_destination_is_refused(self):
        target = self.dest("/opt/neral/lab/runtime/lab.sh")
        os.makedirs(os.path.dirname(target), mode=0o700)
        os.chmod(os.path.dirname(target), 0o700)
        os.symlink(os.path.join(self.tmp, "outside"), target)
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertTrue(os.path.islink(target))

    def test_unsafe_destination_owner_or_mode_is_refused(self):
        runtime = self.dest(install_runtime.RUNTIME_ROOT)
        os.makedirs(runtime, mode=0o755)
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertEqual(stat.S_IMODE(os.lstat(runtime).st_mode), 0o755)

    def test_foreign_owner_of_bind_dir_is_refused_without_chown(self):
        path = self.dest(install_runtime.BIND_DIRS["dags"][0])
        os.makedirs(os.path.dirname(path), mode=0o700)
        os.chmod(os.path.dirname(path), 0o700)
        os.mkdir(path, 0o755)
        os.chmod(path, 0o755)
        with self.assertRaises(install_runtime.InstallError):
            self.install(bind_owners={"dags": (self.owner[0] + 1, self.owner[1]),
                                      "dbt": self.owner})
        self.assertEqual(self.info(install_runtime.BIND_DIRS["dags"][0]).st_uid, self.owner[0])

    def test_missing_required_file_is_refused_before_writes(self):
        os.unlink(os.path.join(self.source, "lab/gen/schema.py"))
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertFalse(os.path.lexists(self.dest("/opt/neral")))

    def test_visudo_failure_blocks_sudoers_publication(self):
        self.visudo = self.make_visudo(exit_code=1)
        with self.assertRaises(install_runtime.InstallError) as caught:
            self.install()
        self.assertEqual(caught.exception.step, "sudoers")
        self.assertIsNotNone(self.visudo_call())
        self.assertFalse(os.path.lexists(self.dest(install_runtime.SUDOERS_PATH)))

    def test_sudoers_line_is_exact_without_wildcards_or_release_root(self):
        self.assertEqual(
            install_runtime.SUDOERS_LINE,
            "ubuntu ALL=(root) NOPASSWD: /usr/bin/python3 -I "
            "/usr/local/lib/neral/receive_solution.py\n")
        self.assertEqual(install_runtime.SUDOERS_LINE.count("\n"), 1)
        for forbidden in ("*", "?", "[", "]", "{", "}", "SETENV", "NOPASSWD: ALL",
                          "--release-root"):
            self.assertNotIn(forbidden, install_runtime.SUDOERS_LINE, forbidden)
        self.assertNotIn("ALL=(root) NOPASSWD: ALL", install_runtime.SUDOERS_LINE)
        import deliver_solution
        self.assertEqual(
            deliver_solution.REMOTE_COMMAND,
            "/usr/bin/sudo -n /usr/bin/python3 -I "
            "/usr/local/lib/neral/receive_solution.py")

    def test_dispatcher_sudoers_line_is_exact_single_deploy_argument(self):
        """Активация разрешена той же точной строкой: единственный аргумент `deploy`, без wildcard."""
        self.assertEqual(
            install_runtime.DISPATCHER_SUDOERS_LINE,
            "ubuntu ALL=(root) NOPASSWD: /usr/bin/python3 -I "
            "/opt/neral/lab/scripts/lab_dispatch.py deploy\n")
        self.assertEqual(install_runtime.DISPATCHER_SUDOERS_LINE.count("\n"), 1)
        for forbidden in ("*", "?", "[", "]", "{", "}", "SETENV", "NOPASSWD: ALL",
                          "--release-root", "sh -c"):
            self.assertNotIn(forbidden, install_runtime.DISPATCHER_SUDOERS_LINE, forbidden)
        import deliver_solution
        self.assertEqual(deliver_solution.REMOTE_DEPLOY_COMMAND,
                         "/usr/bin/sudo -n /usr/bin/python3 -I "
                         "/opt/neral/lab/scripts/lab_dispatch.py deploy")
        self.assertEqual(install_runtime.DISPATCHER_PATH, deliver_solution.REMOTE_DISPATCHER)

    def test_manifest_lists_only_platform_files_without_secrets_or_tests(self):
        seen = set()
        for rel, absolute, _mode in install_runtime.PLATFORM_FILES:
            self.assertFalse(os.path.isabs(rel), rel)
            self.assertNotIn(absolute, seen)
            seen.add(absolute)
            self.assertTrue(rel.startswith(("lab/runtime/", "lab/gen/", "lab/scripts/")), rel)
            name = os.path.basename(rel)
            self.assertNotIn("test_", name)
            self.assertNotIn("secret", rel)
            self.assertNotIn("inventory", rel)
            self.assertNotIn("fixture", rel)
            self.assertNotIn(".git", rel.split("/"))
            if ".env" in name and name != ".env.example":
                self.fail("секретный env в manifest: %s" % rel)
            path = os.path.join(install_runtime._default_source_root(), rel)
            info = os.lstat(path)
            self.assertTrue(stat.S_ISREG(info.st_mode), rel)
            self.assertFalse(os.path.islink(path), rel)
        destinations = [absolute for _rel, absolute, _mode in install_runtime.PLATFORM_FILES]
        self.assertEqual(len(destinations), len(set(destinations)))

    def test_manifest_covers_every_runtime_file_of_the_checkout(self):
        root = install_runtime._default_source_root()
        listed = {rel for rel, _absolute, _mode in install_runtime.PLATFORM_FILES}
        runtime_found = set()
        for dirpath, dirnames, filenames in os.walk(os.path.join(root, "lab/runtime")):
            # __pycache__ — след штатного запуска тестов из lab/runtime, а не файл платформы
            dirnames[:] = [name for name in dirnames if name != "__pycache__"]
            for name in filenames:
                rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
                runtime_found.add(rel)
        excluded = {"lab/runtime/README.md", "lab/runtime/test_runtime.py",
                    "lab/runtime/.gitignore", "lab/runtime/bi/frontend/.gitignore",
                    # локальный рецепт, браузерная приёмка и её образ — на хосте владельца:
                    # на ВМ задания не устанавливаются (L1 #37)
                    "lab/runtime/local-run.md", "lab/runtime/local_acceptance.py",
                    "lab/runtime/images/Dockerfile.browser"}
        self.assertEqual(runtime_found - excluded, {rel for rel in listed
                                                    if rel.startswith("lab/runtime/")})
        scripts = {rel for rel in listed if rel.startswith("lab/scripts/")}
        expected_scripts = {"lab/scripts/%s.py" % name
                            for name in install_runtime.SCRIPT_NAMES}
        self.assertEqual(scripts, expected_scripts)
        for name in install_runtime.SCRIPT_NAMES:
            self.assertTrue(os.path.isfile(os.path.join(root, "lab/scripts/%s.py" % name)))

    def test_install_runs_without_docker_or_network(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            result = self.install()
        self.assertEqual(result["status"], "installed")

    def test_release_root_as_file_is_refused(self):
        path = self.dest("/srv/lab")
        os.makedirs(path, mode=0o700)
        os.chmod(path, 0o700)
        with open(self.dest(install_runtime.RELEASE_ROOT), "w", encoding="utf-8") as handle:
            handle.write("not a directory\n")
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertTrue(os.path.isfile(self.dest(install_runtime.RELEASE_ROOT)))

    def test_symlink_source_root_is_refused(self):
        link = os.path.join(self.tmp, "checkout-link")
        os.symlink(self.source, link)
        with self.assertRaises(install_runtime.InstallError):
            self.install(source_root=link)

    def test_symlink_of_intermediate_source_directory_is_refused_before_writes(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside, mode=0o700)
        os.chmod(outside, 0o700)
        shutil.move(os.path.join(self.source, "lab/runtime"),
                    os.path.join(outside, "runtime"))
        os.symlink(os.path.join(outside, "runtime"),
                   os.path.join(self.source, "lab/runtime"))
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertFalse(os.path.lexists(self.dest("/opt/neral")))
        self.assertFalse(os.path.lexists(self.dest(install_runtime.SUDOERS_PATH)))
        self.assertIsNone(self.visudo_call())

    def test_symlink_of_intermediate_scripts_directory_is_refused_before_writes(self):
        outside = os.path.join(self.tmp, "outside-scripts")
        os.makedirs(outside, mode=0o700)
        os.chmod(outside, 0o700)
        shutil.move(os.path.join(self.source, "lab/scripts"),
                    os.path.join(outside, "scripts"))
        os.symlink(os.path.join(outside, "scripts"),
                   os.path.join(self.source, "lab/scripts"))
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertFalse(os.path.lexists(self.dest("/opt/neral")))
        self.assertIsNone(self.visudo_call())

    def test_source_root_through_symlinked_parent_is_refused(self):
        alias = os.path.join(self.tmp, "alias")
        os.symlink(self.tmp, alias)
        with self.assertRaises(install_runtime.InstallError):
            self.install(source_root=os.path.join(alias, "checkout"))
        self.assertFalse(os.path.lexists(self.dest("/opt/neral")))
        self.assertIsNone(self.visudo_call())

    def test_wrong_mode_destination_file_is_refused_without_rewrite(self):
        self.install()
        target = self.dest("/opt/neral/lab/runtime/lab.sh")
        os.chmod(target, 0o777)
        self.write_source("lab/runtime/lab.sh", "#!/usr/bin/env bash\necho changed\n")
        with self.assertRaises(install_runtime.InstallError):
            self.install()
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o777)
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), b"inert platform file lab/runtime/lab.sh\n")

    def test_wrong_mode_sudoers_is_refused_before_publication(self):
        self.install()
        target = self.dest(install_runtime.SUDOERS_PATH)
        os.chmod(target, 0o644)
        os.unlink(self.visudo_log)
        with self.assertRaises(install_runtime.InstallError) as caught:
            self.install()
        self.assertEqual(caught.exception.step, "sudoers")
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o644)
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), install_runtime.SUDOERS_CONTENT)
        self.assertIsNone(self.visudo_call())


class InstalledLoaderImportTest(unittest.TestCase):
    """Штатная установка раскладывает весь `lab/gen`, который нужен загрузчику.

    `lab/gen/loader.py` импортирует `larch_valley` безусловно (выбор контракта по manifest.case),
    поэтому после установки реальный `import loader` не должен зависеть от исходного checkout:
    проверяется отдельным процессом без `lab/gen` исходников в `sys.path`. Установка идёт во
    временный корень из настоящего checkout; Docker, ClickHouse и сеть не нужны — импорт к базе
    не подключается.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="installed-loader-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.prefix = os.path.join(self.tmp, "root")
        self.owner = (os.geteuid(), os.getegid())
        for rel in SYSTEM_DIRS:
            path = os.path.join(self.prefix, rel)
            os.makedirs(path, exist_ok=True)
            current = path
            while current != self.prefix:
                os.chmod(current, 0o755)
                current = os.path.dirname(current)
        os.chmod(self.prefix, 0o700)
        self.visudo = os.path.join(self.tmp, "visudo")
        with open(self.visudo, "w", encoding="utf-8") as handle:
            handle.write(FAKE_VISUDO % {"log": os.path.join(self.tmp, "visudo.log"),
                                        "exit_code": 0})
        os.chmod(self.visudo, 0o700)

    def test_installed_gen_imports_loader_for_both_datasets(self):
        install_runtime.install(
            source_root=install_runtime._default_source_root(), prefix=self.prefix,
            platform_uid=self.owner[0], platform_gid=self.owner[1], visudo=self.visudo,
            bind_owners={"dags": self.owner, "dbt": self.owner})
        gen = os.path.join(self.prefix, install_runtime.GEN_ROOT.lstrip("/"))
        script = "\n".join([
            "import json, sys",
            "sys.path.insert(0, %r)" % gen,
            "import larch_valley, loader",
            "print(json.dumps({",
            "    'contracts': sorted(loader.CONTRACTS),",
            "    'cases': [loader.contract_for('retail_small').CASE,",
            "              loader.contract_for('larch_valley').CASE],",
            "    'files': [loader.__file__, larch_valley.__file__]}))",
        ])
        # -I: ни cwd, ни PYTHONPATH, ни user site — в sys.path попадает только установленный каталог
        proc = subprocess.run([sys.executable, "-I", "-c", script], cwd=self.tmp,
                              env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["contracts"], ["larch_valley", "retail_small"])
        self.assertEqual(result["cases"], ["retail_small", "larch_valley"])
        for path in result["files"]:
            self.assertTrue(path.startswith(gen + os.sep),
                            "%s: загрузчик импортирован не из установки" % path)


if __name__ == "__main__":
    unittest.main()
