"""Локальные тесты получения точного commit задания из Gitea (stdlib unittest, временный git).

Сеть не используется: production-слой сети подменяется либо собственным локальным git origin
(`file://`), либо инертным fake git, который ничего не исполняет и обращается только к temp-файлам.
Содержимое фикстур инертное; код кандидата не исполняется. Настоящие Gitea/TLS/токены этими
тестами не проверяются.
"""

import contextlib
import errno
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import fetch_solution  # noqa: E402

ASSIGNMENT = "retail-demo"
SECRET = "synthetic-token-123"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": tempfile.gettempdir(),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "fetch-test",
    "GIT_AUTHOR_EMAIL": "fetch@example.test",
    "GIT_COMMITTER_NAME": "fetch-test",
    "GIT_COMMITTER_EMAIL": "fetch@example.test",
    "GIT_AUTHOR_DATE": "2024-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2024-01-01T00:00:00+0000",
}
FAKE_GIT = '''#!/usr/bin/env python3
"""Инертный fake git: пишет argv/env в temp-файл и воспроизводит отказы; к git не обращается."""
import json
import os
import sys
import time

MODE = %(mode)r
RECORD = %(record)r
MARKER = %(marker)r
PIDS = %(pids)r
BULK_BYTES = %(bulk_bytes)d
BULK_FILES = %(bulk_files)d
args = sys.argv[1:]
with open(RECORD, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": args, "env": dict(os.environ)}, sort_keys=True) + "\\n")
workdir = os.path.dirname(args[args.index("-C") + 1]) if "-C" in args else RECORD
bulk = os.path.join(workdir, "bulk.bin")


def spread(count):
    for index in range(count):
        with open(os.path.join(workdir, "f%%05d" %% index), "wb") as handle:
            handle.write(b"y" * BULK_BYTES)


if "init" in args:
    sys.exit(0)
if "fetch" in args:
    if MODE == "hang":
        time.sleep(30)
    if MODE == "flood":
        for _ in range(8):
            os.write(2, b"e" * 65536)
        time.sleep(30)
    if MODE == "orphan":
        # Инертный потомок в той же process group держит pipe после выхода лидера.
        code = ("__import__('time').sleep(1.2); "
                "__import__('pathlib').Path(" + repr(MARKER) + ").write_text('late')")
        child = __import__("subprocess").Popen([sys.executable, "-c", code])
        with open(PIDS, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
        sys.exit(0)
    if MODE == "auth":
        sys.stderr.write("fatal: Authentication failed for 'https://gitea.example/assignments/x.git/' "
                         "token=%(secret)s\\n")
        sys.exit(128)
    if MODE == "weird":
        sys.stderr.write("fatal: something weird at https://gitea.example/secret\\n")
        sys.exit(128)
    if MODE == "child_fsize":
        # Потомок git пишет больше hard-лимита: RLIMIT_FSIZE наследуется и убивает его.
        code = "open(" + repr(bulk) + ", 'wb').write(b'x' * (" + str(BULK_BYTES) + " + 1))"
        child = __import__("subprocess").run([sys.executable, "-c", code])
        size = os.path.getsize(bulk) if os.path.exists(bulk) else -1
        with open(MARKER, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"returncode": child.returncode, "size": size}))
        sys.stderr.write("fatal: fetch-pack: invalid index-pack output\\n")
        sys.exit(128)
    if MODE == "spread":
        spread(BULK_FILES)
        time.sleep(30)
    if MODE == "spread_flood":
        for index in range(BULK_FILES):
            with open(os.path.join(workdir, "f%%05d" %% index), "wb") as handle:
                handle.write(b"y" * BULK_BYTES)
            os.write(2, b"e" * 65536)
        time.sleep(30)
    if MODE == "closed_spread":
        # Оба pipe закрыты сразу, а процесс продолжает писать: EOF не значит конец работы.
        os.close(1)
        os.close(2)
        spread(BULK_FILES)
        time.sleep(30)
    if MODE == "orphan_writer":
        # Лидер выходит, а его потомок продолжает писать в workdir и держит pipe.
        code = ("import os, time\\n"
                "index = 0\\n"
                "while True:\\n"
                "    path = os.path.join(" + repr(workdir) + ", 'w%%05d' %% index)\\n"
                "    with open(path, 'wb') as handle:\\n"
                "        handle.write(b'z' * 65536)\\n"
                "    index += 1\\n"
                "    time.sleep(0.005)\\n")
        child = __import__("subprocess").Popen([sys.executable, "-c", code])
        with open(PIDS, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
        sys.exit(0)
    sys.exit(0)
if "cat-file" in args:
    sys.stdout.write("commit\\n")
    sys.exit(0)
sys.exit(4)
'''


SIGTERM_STAND_IN = '''import os
import sys
import time

sys.path.insert(0, %(script_dir)r)
import fetch_solution
%(cleanup)s

FIXED = %(workdir)r
os.mkdir(FIXED, 0o700)


def stand_in_mkdtemp(prefix=None):
    return FIXED


def blocked_fetch(*args, **kwargs):
    sys.stdout.write("ready\\n")
    sys.stdout.flush()
    time.sleep(30)


fetch_solution.tempfile.mkdtemp = stand_in_mkdtemp
fetch_solution._fetch_and_snapshot = blocked_fetch
sys.exit(fetch_solution.main(["--assignment-id", "retail-demo", "--sha", "0" * 40,
                              "--output-parent", %(parent)r]))
'''


def git(root, *args, input=None):
    proc = subprocess.run(["git", "-C", str(root)] + list(args), input=input,
                          capture_output=True, env=GIT_ENV)
    if proc.returncode != 0:
        raise AssertionError("git %s: %s" % (args[0], proc.stderr.decode("utf-8", "replace")))
    return proc.stdout


def git_text(root, *args, input=None):
    return git(root, *args, input=input).decode("ascii").strip()


def object_layout(mirror):
    """(packs, loose) в mirror: россыпь loose objects означает, что Git распаковал полученный pack."""
    root = Path(mirror) / "objects"
    packs = len(list((root / "pack").glob("*.pack")))
    loose = sum(1 for bucket in root.iterdir()
                if bucket.is_dir() and len(bucket.name) == 2
                for item in bucket.iterdir() if item.is_file())
    return {"packs": packs, "loose": loose}


class Repo:
    """Временный репозиторий с инертным содержимым; коммиты только через git."""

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


class FetchTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fetch-test-"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.parent = self.tmp / "out"
        self.parent.mkdir(mode=0o700)
        self.token = self.write_token()
        self.workdirs = self._workdirs()

    # --- фикстуры ---------------------------------------------------------------

    def _workdirs(self):
        return set(str(path) for path in
                   Path(tempfile.gettempdir()).glob(fetch_solution.WORKDIR_PREFIX + "*"))

    def assert_workdirs_cleaned(self):
        self.assertEqual(self._workdirs() - self.workdirs, set(),
                         "временный каталог загрузки должен быть удалён")

    def write_token(self, name="token", data=(SECRET + "\n").encode("ascii"), mode=0o600):
        path = self.tmp / name
        path.write_bytes(data)
        os.chmod(path, mode)
        return path

    def source(self, token_file=None, ca_file=None, base_url="https://gitea.example.test",
               user="lab-deploy"):
        return fetch_solution.GiteaSource(base_url, user, str(token_file or self.token),
                                          ca_file=ca_file)

    def local_transport(self, origin):
        return fetch_solution.Transport("file://" + str(origin), "file")

    def origin(self, repo):
        path = self.tmp / ("origin-%d.git" % len(list(self.tmp.glob("origin-*.git"))))
        git(self.tmp, "clone", "-q", "--bare", str(repo.path), str(path))
        return path

    def fetch(self, sha, transport, source=None, timeout=60, assignment=ASSIGNMENT, limits=None):
        return fetch_solution.fetch_snapshot(source or self.source(), assignment, sha,
                                            str(self.parent), transport=transport,
                                            git_timeout=timeout, limits=limits)

    def small_limits(self, hard_file_bytes=1024 * 1024, total_bytes=8 * 1024 * 1024, max_files=64,
                     poll_interval=0.02):
        return fetch_solution.FetchLimits(hard_file_bytes=hard_file_bytes,
                                          total_bytes=total_bytes, max_files=max_files,
                                          poll_interval=poll_interval)

    def assert_refused(self, sha, pattern, transport, source=None, timeout=60, limits=None):
        with self.assertRaises(fetch_solution.FetchError) as caught:
            self.fetch(sha, transport, source=source, timeout=timeout, limits=limits)
        self.assertIn(pattern, str(caught.exception))
        self.assert_workdirs_cleaned()
        return caught.exception

    def fail_cleanup(self):
        """Отказ `rmtree` только для нашего workdir загрузки: остальная очистка теста работает."""
        real = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if os.path.basename(str(path)).startswith(fetch_solution.WORKDIR_PREFIX):
                raise OSError(errno.EACCES, "Permission denied")
            return real(path, *args, **kwargs)

        self.addCleanup(self._remove_extra_workdirs)
        return mock.patch.object(fetch_solution.shutil, "rmtree", rmtree)

    def _remove_extra_workdirs(self):
        for path in self._workdirs() - self.workdirs:
            shutil.rmtree(path, True)

    def fake_git(self, mode, bulk_bytes=0, bulk_files=0):
        """PATH с инертным fake git: записывает argv/env в temp-файл."""
        bindir = self.tmp / ("fake-bin-" + mode)
        bindir.mkdir(mode=0o700)
        record = self.tmp / ("fake-record-" + mode)
        marker = self.tmp / ("fake-marker-" + mode)
        pids = self.tmp / ("fake-pids-" + mode)
        script = bindir / "git"
        script.write_text(FAKE_GIT % {"mode": mode, "record": str(record), "secret": SECRET,
                                      "marker": str(marker), "pids": str(pids),
                                      "bulk_bytes": bulk_bytes, "bulk_files": bulk_files})
        script.chmod(0o700)
        self.addCleanup(self._kill_path_child, pids)
        return bindir, record

    def _kill_path_child(self, pids):
        """Страховка теста: потомок fake git не должен пережить прогон."""
        try:
            pid = int(Path(pids).read_text())
        except (OSError, ValueError):
            return
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    def fake_env(self, bindir):
        return mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ["PATH"]})

    def records(self, record):
        if not record.exists():
            return []
        return [json.loads(line) for line in record.read_text().splitlines() if line]

    # --- конфигурация и проверка входа ------------------------------------------

    def test_base_url_is_bare_https_without_ambiguity(self):
        good = {
            "https://gitea.example": "https://gitea.example",
            "https://gitea.example:8443/": "https://gitea.example:8443",
            "https://GITEA.example": "https://gitea.example",
            "https://[::1]:8443": "https://[::1]:8443",
        }
        for url, expected in good.items():
            with self.subTest(url=url):
                self.assertEqual(fetch_solution._validate_base_url(url), expected)
        bad = [
            "", "http://gitea.example", "https://gitea.example/assignments",
            "https://user:pw@gitea.example", "https://gitea.example?x=1",
            "https://gitea.example#frag", "https://gitea.example:0", "https://gitea.example:70000",
            "https://gitea_account.example", "https://gitea.example.", "https://",
            "https://gitea.example /", "https://gitea.example\n",
        ]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(fetch_solution.FetchError):
                    fetch_solution._validate_base_url(url)

    def test_config_from_env_requires_url_user_and_token_path(self):
        base = {fetch_solution.ENV_GITEA_URL: "https://gitea.example",
                fetch_solution.ENV_DEPLOY_USER: "lab-deploy",
                fetch_solution.ENV_TOKEN_FILE: str(self.token)}
        source = fetch_solution.GiteaSource.from_env(base)
        self.assertEqual(source.base_url, "https://gitea.example")
        self.assertEqual(source.user, "lab-deploy")
        self.assertEqual(source.token_file, str(self.token))
        self.assertIsNone(source.ca_file)
        for missing in (fetch_solution.ENV_GITEA_URL, fetch_solution.ENV_DEPLOY_USER,
                        fetch_solution.ENV_TOKEN_FILE):
            with self.subTest(missing=missing):
                environ = dict(base)
                environ.pop(missing)
                with self.assertRaises(fetch_solution.FetchError) as caught:
                    fetch_solution.GiteaSource.from_env(environ)
                self.assertIn(missing, str(caught.exception))
        with self.assertRaises(fetch_solution.FetchError):
            fetch_solution.GiteaSource.from_env({fetch_solution.ENV_GITEA_URL: "https://gitea.example",
                                                fetch_solution.ENV_DEPLOY_USER: "bad user",
                                                fetch_solution.ENV_TOKEN_FILE: str(self.token)})

    def test_token_file_must_be_private_regular_file(self):
        cases = {
            "mode-0644": (self.write_token("t644", mode=0o644), "права 0600"),
            "mode-0640": (self.write_token("t640", mode=0o640), "права 0600"),
            "mode-0700": (self.write_token("t700", mode=0o700), "права 0600"),
            "empty": (self.write_token("tempty", data=b""), "пуст"),
            "two-lines": (self.write_token("tlines", data=b"a\nb\n"), "одну строку"),
            "space": (self.write_token("tspace", data=b"a b\n"), "одну строку"),
            "missing": (self.tmp / "no-token", "не найден"),
        }
        for name, (path, pattern) in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(fetch_solution.FetchError) as caught:
                    fetch_solution.GiteaSource("https://gitea.example", "lab-deploy", str(path))
                self.assertIn(pattern, str(caught.exception))

        link = self.tmp / "token-symlink"
        os.symlink(str(self.token), link)
        with self.assertRaises(fetch_solution.FetchError) as caught:
            fetch_solution.GiteaSource("https://gitea.example", "lab-deploy", str(link))
        self.assertIn("symlink", str(caught.exception))

        directory = self.tmp / "token-dir"
        directory.mkdir(mode=0o700)
        with self.assertRaises(fetch_solution.FetchError):
            fetch_solution.GiteaSource("https://gitea.example", "lab-deploy", str(directory))

        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(fetch_solution.FetchError) as caught:
                fetch_solution.GiteaSource("https://gitea.example", "lab-deploy", str(self.token))
            self.assertIn("другому пользователю", str(caught.exception))

    def test_ca_file_is_optional_and_must_exist(self):
        ca = self.tmp / "ca.pem"
        ca.write_text("inert\n")
        source = self.source(ca_file=str(ca))
        self.assertEqual(source.ca_file, os.path.realpath(str(ca)))
        with self.assertRaises(fetch_solution.FetchError):
            self.source(ca_file=str(self.tmp / "absent.pem"))

    def test_branch_or_short_sha_is_refused_before_any_git(self):
        bindir, record = self.fake_git("happy")
        with self.fake_env(bindir):
            for sha in ("main", "HEAD", "v1", "0" * 39, "0" * 41, "A" * 40, "", "0" * 40 + "\n"):
                with self.subTest(sha=sha):
                    with self.assertRaises(fetch_solution.FetchError) as caught:
                        self.fetch(sha, self.local_transport(self.tmp))
                    self.assertIn("sha", str(caught.exception))
        self.assertEqual(self.records(record), [])
        self.assertFalse((self.parent / ASSIGNMENT).exists())

    # --- production-слой сети и окружение git -----------------------------------

    def test_production_transport_is_https_for_validated_assignment(self):
        transport = fetch_solution._https_transport(self.source(), "retail-demo")
        self.assertEqual(transport.url, "https://gitea.example.test/assignments/retail-demo.git")
        self.assertEqual(transport.allowed_protocols, "https")
        self.assertNotIn("@", transport.url)
        for url in ("ssh://gitea.example/assignments/x.git", "file:///tmp/x.git",
                    "ext::sh -c evil", ""):
            with self.subTest(url=url):
                with self.assertRaises(fetch_solution.FetchError):
                    fetch_solution.Transport(url, "https")
        for assignment in ("../evil", "a/b", "retail demo", ""):
            with self.subTest(assignment=assignment):
                with self.assertRaises(fetch_solution.FetchError):
                    fetch_solution._validate_inputs(assignment, "0" * 40)

    def test_git_command_and_environment_are_restricted(self):
        ca = self.tmp / "ca.pem"
        ca.write_text("inert\n")
        source = self.source(ca_file=str(ca))
        transport = fetch_solution._https_transport(source, ASSIGNMENT)
        workdir = self.tmp / "work"
        workdir.mkdir(mode=0o700)
        env = fetch_solution._git_env(source, transport, str(workdir), str(workdir / "askpass.sh"))
        command = fetch_solution._fetch_command(str(workdir / "mirror.git"), transport, "0" * 40)

        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertEqual(env["HOME"], str(workdir))
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], str(workdir / "gitconfig-absent"))
        self.assertEqual(env["GIT_SSL_CAINFO"], os.path.realpath(str(ca)))
        self.assertEqual(env[fetch_solution.ASKPASS_TOKEN_ENV], str(self.token))
        self.assertNotIn(SECRET, json.dumps(env))
        for option in ("credential.helper=", "http.followRedirects=false", "http.sslVerify=true",
                       "fetch.recurseSubmodules=false"):
            self.assertIn(option, command)
        self.assertNotIn("http.sslVerify=false", command)
        self.assertIn("--no-tags", command)
        self.assertIn("--depth=1", command)
        self.assertEqual(command[-2:], [transport.url, "0" * 40])
        self.assertNotIn(SECRET, json.dumps(command))
        self.assertNotIn(SECRET, json.dumps(fetch_solution._type_command("/m", "0" * 40)))

    def test_inherited_git_settings_and_credential_helper_are_not_used(self):
        bindir, record = self.fake_git("happy")
        source = self.source()
        transport = fetch_solution._https_transport(source, ASSIGNMENT)
        workdir = self.tmp / "work"
        workdir.mkdir(mode=0o700)
        askpass = fetch_solution._write_askpass(str(workdir / "askpass.sh"))
        self.assertEqual(stat.S_IMODE(os.lstat(askpass).st_mode), 0o700)
        env = fetch_solution._git_env(source, transport, str(workdir), askpass)
        inherited = {
            "GIT_DIR": "/tmp/evil", "GIT_ASKPASS": "/tmp/evil-askpass",
            "GIT_CONFIG_GLOBAL": "/tmp/evil-config", "GIT_CONFIG_SYSTEM": "/tmp/evil-system",
            "GIT_SSL_NO_VERIFY": "1", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "store --evil",
            "GIT_SSH_COMMAND": "/tmp/evil-ssh", "GIT_ALLOW_PROTOCOL": "ext",
        }
        with self.fake_env(bindir), mock.patch.dict(os.environ, inherited):
            command = fetch_solution._fetch_command(str(workdir / "mirror.git"), transport,
                                                    "0" * 40)
            fetch_solution._run_git("git fetch", command, env, 10, str(workdir))
        entries = self.records(record)
        self.assertEqual(len(entries), 1)
        recorded = entries[0]
        child_env = recorded["env"]
        for name, value in inherited.items():
            with self.subTest(name=name):
                self.assertNotEqual(child_env.get(name), value)
        self.assertEqual(child_env["GIT_ASKPASS"], askpass)
        self.assertEqual(child_env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(child_env[fetch_solution.ASKPASS_TOKEN_ENV], str(self.token))
        self.assertNotIn(SECRET, json.dumps(child_env))
        self.assertNotIn(SECRET, json.dumps(recorded["argv"]))
        self.assertIn("credential.helper=", recorded["argv"])

    def test_askpass_script_reads_protected_file_and_has_no_secret(self):
        workdir = self.tmp / "work"
        workdir.mkdir(mode=0o700)
        askpass = Path(fetch_solution._write_askpass(str(workdir / "askpass.sh")))
        text = askpass.read_text()
        self.assertNotIn(SECRET, text)
        self.assertIn(fetch_solution.ASKPASS_TOKEN_ENV, text)
        self.assertIn(fetch_solution.ASKPASS_USER_ENV, text)
        self.assertEqual(stat.S_IMODE(askpass.stat().st_mode), 0o700)
        source = self.source()
        env = fetch_solution._git_env(source, fetch_solution._https_transport(source, ASSIGNMENT),
                                      str(workdir), str(askpass))
        user = subprocess.run(["/bin/sh", str(askpass), "Username for 'https://gitea.example': "],
                              capture_output=True, env=env)
        self.assertEqual((user.returncode, user.stdout), (0, b"lab-deploy"))
        password = subprocess.run(["/bin/sh", str(askpass), "Password for 'https://lab-deploy@host': "],
                                  capture_output=True, env=env)
        self.assertEqual((password.returncode, password.stdout), (0, SECRET.encode()))

    def test_workdir_is_removed_on_unexpected_exception_and_interrupt(self):
        """Очистка своего workdir не зависит от типа исключения и не скрывает отмену."""
        for exc_type in (TypeError, KeyboardInterrupt):
            with self.subTest(exc=exc_type.__name__):
                def boom(*args, **kwargs):
                    raise exc_type("inert")

                with mock.patch.object(fetch_solution, "_fetch_and_snapshot", boom):
                    with self.assertRaises(exc_type):
                        self.fetch("0" * 40, self.local_transport(self.tmp))
                self.assert_workdirs_cleaned()

    # --- сбой очистки: сообщение не теряется, отмена сохраняется -------------------

    def test_cleanup_failure_keeps_cancellation_and_is_reported(self):
        """Отмена не превращается в FetchError, код выхода тот же, сбой очистки виден в stderr."""
        for exc_type, arg in ((KeyboardInterrupt, None), (SystemExit, 128 + signal.SIGTERM)):
            with self.subTest(exc=exc_type.__name__):
                def boom(*args, **kwargs):
                    raise exc_type("inert") if arg is None else exc_type(arg)

                err = io.StringIO()
                with self.fail_cleanup(), mock.patch.object(fetch_solution, "_fetch_and_snapshot",
                                                          boom):
                    with contextlib.redirect_stderr(err):
                        with self.assertRaises(exc_type) as caught:
                            self.fetch("0" * 40, self.local_transport(self.tmp))
                self.assertNotIsInstance(caught.exception, fetch_solution.FetchError)
                if arg is not None:
                    self.assertEqual(caught.exception.code, arg)
                else:
                    self.assertEqual(str(caught.exception), "inert")
                report = err.getvalue().splitlines()
                self.assertEqual(len(report), 1, report)
                self.assertIn("предупреждение: не удалось удалить временный каталог", report[0])
                self.assertIn("Permission denied", report[0])
                self.assertNotIn(SECRET, report[0])
                self.assertNotIn("gitea.example", report[0])

    def test_cleanup_failure_is_reported_on_unexpected_exception(self):
        """Неожиданное исключение не подменяется, но сбой очистки не теряется."""
        def boom(*args, **kwargs):
            raise RuntimeError("inert")

        err = io.StringIO()
        with self.fail_cleanup(), mock.patch.object(fetch_solution, "_fetch_and_snapshot", boom):
            with contextlib.redirect_stderr(err):
                with self.assertRaises(RuntimeError):
                    self.fetch("0" * 40, self.local_transport(self.tmp))
        self.assertIn("предупреждение: не удалось удалить временный каталог", err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

    def test_cleanup_failure_on_refusal_is_reported_once_in_fetcherror(self):
        """Отказ получения и сбой очистки — одно сообщение FetchError без дублирования в stderr."""
        def boom(*args, **kwargs):
            raise fetch_solution.FetchError("inert отказ")

        err = io.StringIO()
        with self.fail_cleanup(), mock.patch.object(fetch_solution, "_fetch_and_snapshot", boom):
            with contextlib.redirect_stderr(err):
                with self.assertRaises(fetch_solution.FetchError) as caught:
                    self.fetch("0" * 40, self.local_transport(self.tmp))
        text = str(caught.exception)
        self.assertTrue(text.startswith("inert отказ; "), text)
        self.assertEqual(text.count("не удалось удалить временный каталог"), 1)
        self.assertEqual(err.getvalue(), "")

    def test_cleanup_failure_after_publish_names_published_snapshot(self):
        """Снимок уже опубликован: сбой очистки — FetchError с путём, а не мнимая неудача."""
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        err = io.StringIO()
        with self.fail_cleanup():
            with contextlib.redirect_stderr(err):
                with self.assertRaises(fetch_solution.FetchError) as caught:
                    self.fetch(sha, transport)
        text = str(caught.exception)
        self.assertIn("снимок подготовлен", text)
        self.assertIn(str(self.parent / ASSIGNMENT / sha), text)
        self.assertEqual(err.getvalue(), "")
        self.assertTrue((self.parent / ASSIGNMENT / sha / "dbt/models/m.sql").is_file())

    def test_successful_cleanup_reports_nothing_on_cancel(self):
        """Штатная очистка при отмене не добавляет никакой диагностики."""
        def boom(*args, **kwargs):
            raise KeyboardInterrupt("inert")

        err = io.StringIO()
        with mock.patch.object(fetch_solution, "_fetch_and_snapshot", boom):
            with contextlib.redirect_stderr(err):
                with self.assertRaises(KeyboardInterrupt):
                    self.fetch("0" * 40, self.local_transport(self.tmp))
        self.assertEqual(err.getvalue(), "")
        self.assert_workdirs_cleaned()

    def test_mirror_directory_is_0700_under_umask_022(self):
        """mirror создаётся 0700 сам и проверяется после init: umask пользователя его не раскрывает."""
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        modes = {}
        original = fetch_solution._run_git

        def spy(label, command, env, timeout, workdir=None, limits=None):
            try:
                return original(label, command, env, timeout, workdir, limits)
            finally:
                mirror = command[command.index("-C") + 1] if "-C" in command else command[-1]
                if os.path.isdir(mirror):
                    modes[label] = stat.S_IMODE(os.lstat(mirror).st_mode)

        previous = os.umask(0o022)
        try:
            with mock.patch.object(fetch_solution, "_run_git", spy):
                result = self.fetch(sha, transport)
        finally:
            os.umask(previous)
        self.assertEqual(result["status"], "published")
        self.assertEqual(modes, {"git init": 0o700, "git fetch": 0o700, "git cat-file": 0o700})
        self.assert_workdirs_cleaned()

    # --- настоящее получение с локальным origin ---------------------------------

    def test_fetches_exact_old_sha_and_materializes_snapshot(self):
        repo = Repo(self.tmp / "src")
        repo.write("README.md", "readme\n")
        repo.write("docker-compose.yml", "services: {}\n")
        repo.write("airflow/dags/dag.py", "print('old')\n")
        repo.write("dbt/models/m.sql", "select 1\n")
        old_sha = repo.commit("old")
        repo.write("airflow/dags/dag.py", "print('new')\n")
        new_sha = repo.commit("new")
        self.assertNotEqual(old_sha, new_sha)
        transport = self.local_transport(self.origin(repo))

        result = self.fetch(old_sha, transport)

        self.assertEqual(result["commit"], old_sha)
        self.assertEqual(result["assignment_id"], ASSIGNMENT)
        self.assertEqual(result["status"], "published")
        self.assertFalse(result["reused"])
        destination = Path(result["destination"])
        self.assertEqual(destination.name, old_sha)
        self.assertEqual(destination.parent.name, ASSIGNMENT)
        self.assertEqual((destination / "airflow/dags/dag.py").read_text(), "print('old')\n")
        self.assertEqual((destination / "dbt/models/m.sql").read_text(), "select 1\n")
        self.assertFalse((destination / "docker-compose.yml").exists())
        self.assertFalse((destination / "README.md").exists())
        self.assertEqual(sorted(item["path"] for item in result["manifest"]["files"]),
                         ["airflow/dags/dag.py", "dbt/models/m.sql"])
        self.assertNotIn("https://", json.dumps(result))
        self.assertNotIn(SECRET, json.dumps(result))
        self.assert_workdirs_cleaned()

    def test_submission_fetch_includes_inert_materials(self):
        repo = Repo(self.tmp / "src")
        repo.write("README.md", "readme\n")
        repo.write("docs/raw.md", "raw\n")
        repo.write("sql/analysis.sql", "select 1\n")
        repo.write(".agents/skills/bi/SKILL.md", "skill\n")
        repo.write("bi/api/main.py", "app = None\n")
        repo.write("docker-compose.yml", "ignored\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))

        result = fetch_solution.fetch_snapshot(self.source(), ASSIGNMENT, sha, str(self.parent),
                                               transport=transport, submission=True)

        self.assertEqual(result["manifest"]["kind"],
                         fetch_solution.solution_snapshot.KIND_SUBMISSION)
        self.assertEqual(sorted(item["path"] for item in result["manifest"]["files"]),
                         [".agents/skills/bi/SKILL.md", "README.md", "bi/api/main.py",
                          "docs/raw.md", "sql/analysis.sql"])
        self.assertFalse((Path(result["destination"]) / "docker-compose.yml").exists())
        self.assert_workdirs_cleaned()

    def test_repeat_of_same_commit_is_reused(self):
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))

        first = self.fetch(sha, transport)
        second = self.fetch(sha, transport)

        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(second["status"], "reused")
        self.assertEqual(second["destination"], first["destination"])
        self.assertEqual(second["manifest"], first["manifest"])
        self.assert_workdirs_cleaned()

    def test_missing_commit_is_refused_without_snapshot(self):
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        repo.commit()
        transport = self.local_transport(self.origin(repo))

        error = self.assert_refused("1" * 40, "сервер не отдал точный объект", transport)

        self.assertIn("1" * 40, str(error))
        self.assertFalse((self.parent / ASSIGNMENT).exists())

    def test_object_that_is_not_commit_is_refused(self):
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        repo.commit()
        git(repo.path, "tag", "-a", "v1", "-m", "inert tag")
        tag_sha = git_text(repo.path, "rev-parse", "v1")
        self.assertEqual(git_text(repo.path, "cat-file", "-t", tag_sha), "tag")
        transport = self.local_transport(self.origin(repo))

        self.assert_refused(tag_sha, "не является commit", transport)
        self.assertFalse((self.parent / ASSIGNMENT / tag_sha).exists())

    def test_snapshot_refusal_keeps_no_destination(self):
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        os.symlink("m.sql", repo.path / "dbt/link.sql")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))

        self.assert_refused(sha, "symlink", transport)
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())

    # --- лимиты недоверенного получения ------------------------------------------

    def test_production_limits_are_fixed_and_validated(self):
        """Production-границы — константы модуля; меньшие значения только внутренний API."""
        self.assertEqual(fetch_solution.DEFAULT_LIMITS.hard_file_bytes, 64 * 1024 * 1024)
        self.assertEqual(fetch_solution.DEFAULT_LIMITS.total_bytes, 128 * 1024 * 1024)
        self.assertEqual(fetch_solution.DEFAULT_LIMITS.max_files, 4096)
        self.assertEqual(fetch_solution.DEFAULT_LIMITS.poll_interval, 0.1)
        self.assertGreaterEqual(fetch_solution.PACK_UNPACK_LIMIT, 1)
        for name, kwargs in (("hard_file_bytes", {"hard_file_bytes": 0}),
                             ("total_bytes", {"total_bytes": -1}),
                             ("max_files", {"max_files": True}),
                             ("poll_interval", {"poll_interval": 0})):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    fetch_solution.FetchLimits(**kwargs)

    def test_fetch_command_keeps_received_objects_packed(self):
        transport = fetch_solution.Transport("file:///tmp/origin.git", "file")
        command = fetch_solution._fetch_command("/m", transport, "0" * 40)
        limit = "%d" % fetch_solution.PACK_UNPACK_LIMIT
        self.assertIn("fetch.unpackLimit=" + limit, command)
        self.assertIn("transfer.unpackLimit=" + limit, command)
        self.assertEqual(command[-2:], [transport.url, "0" * 40])

    def test_normal_fetch_stores_one_pack_without_loose_objects(self):
        """Нормальное локальное получение — один pack: россыпи loose objects после fetch нет."""
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/m.sql", "select 1\n")
        repo.write("bi/api/main.py", "app = None\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        layouts = {}
        original = fetch_solution._run_git

        def spy(label, command, env, timeout, workdir=None, limits=None):
            try:
                return original(label, command, env, timeout, workdir, limits)
            finally:
                if label == "git fetch" and "-C" in command:
                    layouts[label] = object_layout(command[command.index("-C") + 1])

        with mock.patch.object(fetch_solution, "_run_git", spy):
            result = self.fetch(sha, transport)

        self.assertEqual(result["status"], "published")
        self.assertEqual(layouts, {"git fetch": {"packs": 1, "loose": 0}})
        self.assert_workdirs_cleaned()

    def test_descendant_of_git_inherits_hard_file_limit(self):
        """RLIMIT_FSIZE получает не только git, но и его потомок: писать больше лимита нельзя."""
        bindir, _ = self.fake_git("child_fsize", bulk_bytes=256 * 1024)
        limits = self.small_limits(hard_file_bytes=64 * 1024)
        with self.fake_env(bindir):
            error = self.assert_refused("0" * 40, "pack не принят",
                                        self.local_transport(self.tmp), limits=limits)
        marker = json.loads((self.tmp / "fake-marker-child_fsize").read_text())
        self.assertNotEqual(marker["returncode"], 0, marker)
        self.assertLessEqual(marker["size"], limits.hard_file_bytes, marker)
        self.assertNotIn(SECRET, str(error))
        self.assertNotIn("gitea.example", str(error))

    def test_workdir_total_volume_limit_refuses_during_fetch(self):
        """Совокупный объём своего workdir выше soft-лимита: отказ до снимка и уборка своего."""
        bindir, _ = self.fake_git("spread", bulk_bytes=8192, bulk_files=64)
        limits = self.small_limits(total_bytes=64 * 1024)
        with self.fake_env(bindir):
            started = time.monotonic()
            error = self.assert_refused("0" * 40, "soft-лимит объёма",
                                        self.local_transport(self.tmp), limits=limits)
            self.assertLess(time.monotonic() - started, 10)
        self.assertNotIn("не завершился", str(error))
        self.assertNotIn(SECRET, str(error))
        self.assertNotIn("gitea.example", str(error))
        self.assertFalse((self.parent / ASSIGNMENT).exists())

    def test_workdir_file_count_limit_refuses_during_fetch(self):
        bindir, _ = self.fake_git("spread", bulk_bytes=1, bulk_files=64)
        limits = self.small_limits(max_files=12)
        with self.fake_env(bindir):
            error = self.assert_refused("0" * 40, "soft-лимит числа файлов",
                                        self.local_transport(self.tmp), limits=limits)
        self.assertNotIn("не завершился", str(error))
        self.assertFalse((self.parent / ASSIGNMENT).exists())

    def test_real_git_pack_over_hard_file_limit_is_refused(self):
        """Настоящий git: pack больше hard-лимита файла — отказ до снимка, своего не остаётся."""
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/big.bin", os.urandom(300 * 1024))
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        limits = self.small_limits(hard_file_bytes=64 * 1024)
        error = self.assert_refused(sha, "pack не принят", transport, limits=limits)
        self.assertNotIn(SECRET, str(error))
        self.assertNotIn("gitea.example", str(error))
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())

    def test_real_git_total_volume_limit_is_enforced(self):
        """Настоящий git: pack укладывается в лимит файла, но каталог выше soft-лимита."""
        repo = Repo(self.tmp / "src")
        repo.write("dbt/models/a.bin", os.urandom(200 * 1024))
        repo.write("dbt/models/b.bin", os.urandom(200 * 1024))
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        limits = self.small_limits(hard_file_bytes=4 * 1024 * 1024, total_bytes=128 * 1024)
        self.assert_refused(sha, "soft-лимит объёма", transport, limits=limits)
        self.assertFalse((self.parent / ASSIGNMENT / sha).exists())

    def test_workdir_walk_skips_symlink_and_special_file(self):
        """Обход своего каталога не идёт по symlink и не задерживается на спецфайле."""
        workdir = self.tmp / "walk"
        workdir.mkdir(mode=0o700)
        (workdir / "regular.bin").write_bytes(b"x" * 1024)
        os.symlink("/etc/passwd", workdir / "outside-link")
        os.mkfifo(workdir / "pipe")
        limits = self.small_limits(total_bytes=4096, max_files=1)

        self.assertEqual(fetch_solution._check_workdir_limits(str(workdir), limits), (1024, 1))

        (workdir / "second.bin").write_bytes(b"y")
        with self.assertRaises(fetch_solution._WorkdirLimit) as caught:
            fetch_solution._check_workdir_limits(str(workdir), limits)
        self.assertIn("soft-лимит числа файлов", str(caught.exception))

    def test_limit_check_refuses_on_walk_error(self):
        """PermissionError/EIO при обходе — явный отказ, а не успешный «0 байт»."""
        workdir = self.tmp / "walk"
        workdir.mkdir(mode=0o700)
        (workdir / "a.bin").write_bytes(b"x")
        limits = self.small_limits()
        real_scandir = os.scandir

        class UnreadableEntry:
            path = str(workdir / "a.bin")

            def stat(self, follow_symlinks=False):
                raise PermissionError(errno.EACCES, "Permission denied")

        cases = (
            ("scandir EACCES", PermissionError(errno.EACCES, "Permission denied")),
            ("scandir EIO", OSError(errno.EIO, "I/O error")),
            ("stat EACCES", UnreadableEntry()),
        )
        for name, failure in cases:
            with self.subTest(name=name):
                def scandir(path=".", _failure=failure):
                    if str(path) != str(workdir):
                        return real_scandir(path)
                    if isinstance(_failure, OSError):
                        raise _failure
                    return contextlib.nullcontext([_failure])

                with mock.patch.object(fetch_solution.os, "scandir", scandir):
                    with self.assertRaises(fetch_solution._LimitCheckFailed) as caught:
                        fetch_solution._check_workdir_limits(str(workdir), limits)
                text = str(caught.exception)
                self.assertIn("не удалась", text)
                self.assertNotIn("Permission denied", text)
                self.assertNotIn("I/O error", text)
                self.assertNotIn(str(workdir), text)

    def test_limit_check_refuses_when_workdir_is_gone_or_replaced(self):
        """Исчез/подменён сам workdir — не успешная проверка: подтверждённого размера нет."""
        gone = self.tmp / "gone"
        self.assertFalse(gone.exists())
        with self.assertRaises(fetch_solution._LimitCheckFailed) as caught:
            fetch_solution._check_workdir_limits(str(gone), self.small_limits())
        self.assertIn("исчез или подменён", str(caught.exception))
        self.assertNotIn(str(gone), str(caught.exception))

        replaced = self.tmp / "replaced"
        replaced.write_bytes(b"not a directory")
        with self.assertRaises(fetch_solution._LimitCheckFailed):
            fetch_solution._check_workdir_limits(str(replaced), self.small_limits())

    def test_limit_check_skips_child_entry_removed_by_git(self):
        """Удалённый дочерний entry — ожидаемая гонка с git, а не отказ."""
        workdir = self.tmp / "race"
        workdir.mkdir(mode=0o700)
        target = workdir / "tmp_pack_race"
        target.write_bytes(b"x" * 16)
        with os.scandir(workdir) as scan:
            entries = list(scan)
        target.unlink()
        real_scandir = os.scandir

        def scandir(path="."):
            if str(path) == str(workdir):
                return contextlib.nullcontext(list(entries))
            return real_scandir(path)

        with mock.patch.object(fetch_solution.os, "scandir", scandir):
            self.assertEqual(fetch_solution._check_workdir_limits(str(workdir), self.small_limits()),
                             (0, 0))

    def test_walk_error_refuses_fetch_and_cleans_up(self):
        """Ошибка обхода workdir во время git — отказ, а не загрузка «вслепую»."""
        bindir, _ = self.fake_git("spread", bulk_bytes=8192, bulk_files=8)
        real_scandir = os.scandir
        prefix = str(Path(tempfile.gettempdir()) / fetch_solution.WORKDIR_PREFIX)

        def scandir(path="."):
            if str(path).startswith(prefix):
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_scandir(path)

        with self.fake_env(bindir), mock.patch.object(fetch_solution.os, "scandir", scandir):
            started = time.monotonic()
            error = self.assert_refused("0" * 40, "проверка границ",
                                        self.local_transport(self.tmp), limits=self.small_limits())
            self.assertLess(time.monotonic() - started, 15)
        self.assertNotIn("не завершился", str(error))
        self.assertNotIn("Permission denied", str(error))
        self.assertNotIn(prefix, str(error))

    def test_limit_check_continues_after_pipes_are_closed(self):
        """Оба pipe закрыты, а процесс пишет: отказ по лимиту раньше timeout, а не по нему."""
        bindir, _ = self.fake_git("closed_spread", bulk_bytes=8192, bulk_files=64)
        limits = self.small_limits(total_bytes=64 * 1024)
        with self.fake_env(bindir):
            started = time.monotonic()
            error = self.assert_refused("0" * 40, "soft-лимит объёма",
                                        self.local_transport(self.tmp), limits=limits, timeout=30)
            self.assertLess(time.monotonic() - started, 15)
        self.assertNotIn("не завершился", str(error))

    def test_limit_check_works_without_stdout_and_under_stderr_flood(self):
        """Молчащий stdout и постоянный поток stderr не мешают проверке границ."""
        bindir, _ = self.fake_git("spread_flood", bulk_bytes=8192, bulk_files=64)
        limits = self.small_limits(total_bytes=64 * 1024)
        with self.fake_env(bindir):
            started = time.monotonic()
            error = self.assert_refused("0" * 40, "soft-лимит объёма",
                                        self.local_transport(self.tmp), limits=limits)
            self.assertLess(time.monotonic() - started, 10)
        self.assertNotIn("не завершился", str(error))

    def test_orphan_writer_child_does_not_survive_limit_refusal(self):
        """Лидер вышел, но потомок продолжает писать: превышение границ убивает всю группу."""
        bindir, _ = self.fake_git("orphan_writer")
        pids = self.tmp / "fake-pids-orphan_writer"
        limits = self.small_limits(total_bytes=512 * 1024)
        with self.fake_env(bindir):
            started = time.monotonic()
            error = self.assert_refused("0" * 40, "soft-лимит объёма",
                                        self.local_transport(self.tmp), limits=limits, timeout=30)
            self.assertLess(time.monotonic() - started, 15)
        self.assertNotIn("не завершился", str(error))
        child = int(pids.read_text())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            self.fail("потомок git продолжил писать после отказа по лимиту")

    def test_missing_prlimit_is_explicit_refusal(self):
        """Без prlimit hard-лимит файла не применить: отказ до запуска git."""
        bindir, record = self.fake_git("happy")
        real_which = shutil.which

        def which(name, *args, **kwargs):
            if name == fetch_solution.PRLIMIT_NAME:
                return None
            return real_which(name, *args, **kwargs)

        with self.fake_env(bindir), mock.patch.object(fetch_solution.shutil, "which", which):
            error = self.assert_refused("0" * 40, "prlimit не найден",
                                        self.local_transport(self.tmp))
        self.assertEqual(self.records(record), [])
        self.assertNotIn(SECRET, str(error))

    def test_prlimit_that_cannot_apply_limit_refuses(self):
        """prlimit есть, но лимит не применился: отказ, а не загрузка без границы файла."""
        bindir, record = self.fake_git("happy")
        bindir_prlimit = self.tmp / "fake-prlimit-bin"
        bindir_prlimit.mkdir(mode=0o700)
        script = bindir_prlimit / fetch_solution.PRLIMIT_NAME
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o700)
        environ = {"PATH": str(bindir) + os.pathsep + str(bindir_prlimit) + os.pathsep
                   + os.environ["PATH"]}
        with mock.patch.dict(os.environ, environ):
            error = self.assert_refused("0" * 40, "не применил hard-лимит",
                                        self.local_transport(self.tmp))
        self.assertEqual(self.records(record), [])
        self.assertNotIn(SECRET, str(error))

    # --- отказы и deadline fake git ---------------------------------------------

    def test_hung_fetch_is_bounded(self):
        bindir, record = self.fake_git("hang")
        with self.fake_env(bindir):
            started = time.monotonic()
            self.assert_refused("0" * 40, "не завершился за", self.local_transport(self.tmp),
                                timeout=0.5)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10)
        self.assertTrue(any("fetch" in entry["argv"] for entry in self.records(record)))

    def test_flooded_stderr_hanging_fetch_is_bounded(self):
        bindir, _ = self.fake_git("flood")
        with self.fake_env(bindir):
            started = time.monotonic()
            self.assert_refused("0" * 40, "не завершился за", self.local_transport(self.tmp),
                                timeout=0.5)
            self.assertLess(time.monotonic() - started, 10)

    def test_timeout_terminates_whole_process_group(self):
        """Лидер fake git уже вышел, его потомок держит pipe и пишет marker позже deadline."""
        bindir, _ = self.fake_git("orphan")
        marker = self.tmp / "fake-marker-orphan"
        pids = self.tmp / "fake-pids-orphan"
        with self.fake_env(bindir):
            started = time.monotonic()
            self.assert_refused("0" * 40, "не завершился за", self.local_transport(self.tmp),
                                timeout=0.3)
            self.assertLess(time.monotonic() - started, 10)
        child = int(pids.read_text())
        time.sleep(1.5)  # marker был бы записан через 1.2 с, если бы потомок выжил
        self.assertFalse(marker.exists(), "потомок git пережил timeout и дописал marker")
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_auth_failure_is_classified_without_raw_stderr(self):
        bindir, _ = self.fake_git("auth")
        with self.fake_env(bindir):
            error = self.assert_refused("0" * 40, "отказ доступа", self.local_transport(self.tmp))
        text = str(error)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("gitea.example", text)
        self.assertNotIn("fatal", text)

    def test_unexpected_fetch_failure_is_generic(self):
        bindir, _ = self.fake_git("weird")
        with self.fake_env(bindir):
            error = self.assert_refused("0" * 40, "завершился отказом",
                                        self.local_transport(self.tmp))
        self.assertNotIn("gitea.example", str(error))
        self.assertNotIn("secret", str(error))

    # --- CLI ---------------------------------------------------------------------

    def cli_env(self, **overrides):
        environ = {
            fetch_solution.ENV_GITEA_URL: "https://gitea.example.test",
            fetch_solution.ENV_DEPLOY_USER: "lab-deploy",
            fetch_solution.ENV_TOKEN_FILE: str(self.token),
        }
        environ.update(overrides)
        return mock.patch.dict(os.environ, environ)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fetch_solution.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_publishes_snapshot_without_url_or_secret(self):
        repo = Repo(self.tmp / "src")
        repo.write("bi/api/main.py", "app = None\n")
        sha = repo.commit()
        transport = self.local_transport(self.origin(repo))
        with self.cli_env(), mock.patch.object(fetch_solution, "_https_transport",
                                               return_value=transport):
            code, out, err = self.run_cli("--assignment-id", ASSIGNMENT, "--sha", sha,
                                          "--output-parent", str(self.parent))
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        result = json.loads(out)
        self.assertEqual(result["commit"], sha)
        self.assertEqual(result["status"], "published")
        self.assertNotIn("https://", out)
        self.assertNotIn(SECRET, out)
        self.assertEqual((Path(result["destination"]) / "bi/api/main.py").read_text(),
                         "app = None\n")
        self.assert_workdirs_cleaned()

    def test_cli_sigterm_cleans_workdir(self):
        """SIGTERM в CLI — штатная отмена: workdir удаляется, код выхода 128+15."""
        workdir = self.tmp / "sigterm-workdir"
        script = self.tmp / "sigterm-stand-in.py"
        script.write_text(SIGTERM_STAND_IN % {
            "script_dir": str(Path(fetch_solution.__file__).parent), "workdir": str(workdir),
            "parent": str(self.parent), "cleanup": ""})
        environ = dict(os.environ, **{fetch_solution.ENV_GITEA_URL: "https://gitea.example.test",
                                      fetch_solution.ENV_DEPLOY_USER: "lab-deploy",
                                      fetch_solution.ENV_TOKEN_FILE: str(self.token)})
        proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=environ)
        self.addCleanup(self._reap_process, proc)
        self.assertEqual(proc.stdout.readline(), b"ready\n")
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, err)
        self.assertFalse(workdir.exists(), "временный каталог должен быть удалён при SIGTERM")

    def test_cli_sigterm_reports_cleanup_failure_and_keeps_exit_code(self):
        """SIGTERM со сбоем очистки: код выхода 128+15 сохраняется, сообщение видно в stderr."""
        workdir = self.tmp / "sigterm-cleanup-fail-workdir"
        script = self.tmp / "sigterm-cleanup-fail.py"
        script.write_text(SIGTERM_STAND_IN % {
            "script_dir": str(Path(fetch_solution.__file__).parent), "workdir": str(workdir),
            "parent": str(self.parent),
            "cleanup": "fetch_solution._remove_workdir = lambda path: "
                       "'не удалось удалить временный каталог загрузки %s (synthetic)' % path"})
        self.addCleanup(shutil.rmtree, workdir, True)
        environ = dict(os.environ, **{fetch_solution.ENV_GITEA_URL: "https://gitea.example.test",
                                      fetch_solution.ENV_DEPLOY_USER: "lab-deploy",
                                      fetch_solution.ENV_TOKEN_FILE: str(self.token)})
        proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=environ)
        self.addCleanup(self._reap_process, proc)
        self.assertEqual(proc.stdout.readline(), b"ready\n")
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, err)
        text = err.decode("utf-8", "replace")
        self.assertIn("предупреждение: не удалось удалить временный каталог загрузки", text)
        self.assertNotIn(SECRET, text)
        self.assertTrue(workdir.exists(), "сбой очистки должен быть виден по оставшемуся каталогу")

    def _reap_process(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate()

    def test_cli_refuses_branch_and_reports_code_2(self):
        with self.cli_env():
            code, out, err = self.run_cli("--assignment-id", ASSIGNMENT, "--sha", "main",
                                          "--output-parent", str(self.parent))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("отказ:", err)
        self.assertIn("полный 40-hex", err)
        self.assertNotIn(SECRET, err)
        self.assert_workdirs_cleaned()

    def test_cli_refuses_unsafe_token_file_without_reading_it(self):
        unsafe = self.write_token("token-0644", mode=0o644)
        with self.cli_env(**{fetch_solution.ENV_TOKEN_FILE: str(unsafe)}):
            code, _, err = self.run_cli("--assignment-id", ASSIGNMENT, "--sha", "0" * 40,
                                        "--output-parent", str(self.parent))
        self.assertEqual(code, 2)
        self.assertIn("0600", err)
        self.assertNotIn(SECRET, err)


if __name__ == "__main__":
    unittest.main()
