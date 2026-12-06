"""Локальные тесты подготовки установленного runtime (stdlib unittest, temp-FS, инертные fake
lab.sh/docker).

Настоящие Docker, SSH, облако, образы и сети не затрагиваются: `lab.sh` и `docker` подменяются
инертными процессами с журналом вызовов, `docker image inspect` отвечает по конфигу теста, все
пути — временный `prefix`. Владельцы bind-каталогов — текущий euid (настоящие 50000/10001 не
меняются). Команда подготовки не должна вызывать `docker pull/build/run`: любой такой вызов fake
docker фиксирует в журнале и завершает кодом 9, что валит сценарий.
"""

import contextlib
import errno
import fcntl
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import activate_solution  # noqa: E402
import initialize_runtime  # noqa: E402
import install_runtime  # noqa: E402

SECRET_VALUE_PREFIX = "SYNTHETIC-SECRETVALUE"

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Инертный fake docker: журнал argv и наличие образов из docker-config.json; без сети."""
import json
import os
import sys
import time

base = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(base, "docker-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv}) + "\n")
with open(os.path.join(base, "docker-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
if config.get("sleep"):
    time.sleep(float(config["sleep"]))
if argv[:2] == ["image", "inspect"]:
    sys.exit(0 if argv[2] not in config.get("missing", []) else 1)
sys.exit(int(config.get("other", 9)))
'''

FAKE_LAB = r'''#!/usr/bin/env python3
"""Инертный fake lab.sh: журнал вызовов, синтетический state вне git, заданные коды фаз.

Повторяет контракт принятого B2 только в той части, от которой зависит подготовка: init создаёт
`base.env` (блок образов из `.env.example`), `secret.env`, `page-password` и датасет seed 42, а
остальные команды пишут журнал и возвращают заданный код. Docker не вызывается.
"""
import json
import os
import subprocess
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "lab-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
argv = sys.argv[1:]
cmd = argv[0] if argv else ""
state = os.environ["LAB_STATE"]
TRACKED_ENV = ["LAB_STATE", "LAB_LOADER_IMAGE", "LAB_BI_BUILDER_IMAGE", "COMPOSE_PROJECT_NAME",
               "COMPOSE_FILE", "DOCKER_HOST", "DOCKER_CONTEXT", "GIT_TOKEN", "GIT_DIR",
               "AWS_SECRET_ACCESS_KEY", "GATEWAY_TOKEN", "PATH"]
with open(os.path.join(here, "lab-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv, "lab_state": state,
                             "env": {k: os.environ.get(k) for k in TRACKED_ENV}}) + "\n")

# «сырой» вывод команды с секретом: подготовка не должна его транслировать
leak = "SYNTHETIC-SECRETVALUE-output-of-" + cmd
print(leak)
print(leak, file=sys.stderr)

SECRET_KEYS = %(secret_keys)s
SECRET_VALUE_PREFIX = %(secret_prefix)s


def write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, mode)


def images_block():
    with open(os.path.join(here, ".env.example"), encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    out, inside = [], False
    for line in lines:
        if line.startswith("# --- образы"):
            inside = True
            continue
        if not inside or not line.strip() or line.startswith("#"):
            continue
        out.append(line)
        if line.startswith("CADDY_IMAGE="):
            break
    return "".join(item + "\n" for item in out)


if cmd == "init":
    write(os.path.join(state, "base.env"),
          "# Образы платформенного runtime. Сгенерировано lab.sh init; вне git.\n" + images_block())
    if config.get("init_partial"):
        sys.exit(0)
    nonce = os.urandom(6).hex()
    secrets = "".join("%%s='%%s-%%s-%%s'\n" %% (key, SECRET_VALUE_PREFIX, key, nonce)
                      for key in SECRET_KEYS)
    write(os.path.join(state, "secret.env"), secrets)
    write(os.path.join(state, "page-password"), nonce + "\n")
    write(os.path.join(state, "dataset", "manifest.json"), '{"seed": 42}\n')
    sys.exit(int(config.get("init_exit", 0)))
if cmd == "start":
    if config.get("start_sleep"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with open(os.path.join(here, "start-child.pid"), "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
        time.sleep(float(config["start_sleep"]))
    sys.exit(int(config.get("start_exit", 0)))
if cmd == "health":
    sys.exit(int(config.get("health_exit", 0)))
if cmd == "reset-raw":
    if config.get("raw_sleep"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        with open(os.path.join(here, "raw-child.pid"), "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
        time.sleep(float(config["raw_sleep"]))
    sys.exit(int(config.get("raw_exit", 0)))
sys.exit(int(config.get("default_exit", 0)))
'''


def _mkdir(path, mode):
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)


def _write(path, data, mode):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data.encode("utf-8") if isinstance(data, str) else data)
    os.chmod(path, mode)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="initialize-runtime-")
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        # установленное дерево (install_runtime): runtime/gen под prefix, bind-каталоги под /srv/lab
        self.prefix = os.path.join(self.tmp, "root")
        _mkdir(self.prefix, 0o700)
        _mkdir(self.dest(install_runtime.GEN_ROOT), install_runtime.PRIVATE_MODE)
        _mkdir(self.dest(install_runtime.WORK_ROOT), install_runtime.WORK_DIR_MODE)
        self.owners = {"dags": (os.geteuid(), os.getegid()),
                       "dbt": (os.geteuid(), os.getegid())}
        for component, (path, _uid, _gid) in install_runtime.BIND_DIRS.items():
            _mkdir(self.dest(path), install_runtime.BIND_MODE)

        self.runtime = os.path.join(self.tmp, "runtime")
        _mkdir(self.runtime, install_runtime.PRIVATE_MODE)
        self.lab_sh = os.path.join(self.runtime, "lab.sh")
        self.example = os.path.join(self.runtime, ".env.example")
        with open(os.path.join(os.path.dirname(__file__), "..", "runtime", ".env.example"),
                  "rb") as handle:
            example = handle.read()
        _write(self.lab_sh, FAKE_LAB % {
            "secret_keys": json.dumps(list(initialize_runtime.REQUIRED_SECRETS)),
            "secret_prefix": json.dumps(SECRET_VALUE_PREFIX)}, 0o755)
        _write(self.example, example, install_runtime.CONFIG_MODE)
        _write(os.path.join(self.runtime, "compose.yml"), b"services: {}\n",
               install_runtime.CONFIG_MODE)

        self.bin = os.path.join(self.tmp, "bin")
        _mkdir(self.bin, 0o700)
        _write(os.path.join(self.bin, "docker"), FAKE_DOCKER, 0o755)

        self.state = os.path.join(self.runtime, initialize_runtime.STATE_DIR_NAME)
        self.work = os.path.join(self.state, initialize_runtime.INIT_DIR_NAME)
        self.configure_docker({})
        self.configure_lab({})

    # --- окружение -------------------------------------------------------
    def dest(self, absolute):
        return os.path.join(self.prefix, absolute.lstrip("/"))

    def configure_docker(self, config):
        _write(os.path.join(self.bin, "docker-config.json"), json.dumps(config), 0o600)

    def configure_lab(self, config):
        _write(os.path.join(self.runtime, "lab-config.json"), json.dumps(config), 0o600)

    def docker_calls(self):
        path = os.path.join(self.bin, "docker-calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line)["argv"] for line in handle if line.strip()]

    def lab_calls(self):
        path = os.path.join(self.runtime, "lab-calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def lab_commands(self):
        return [call["argv"] for call in self.lab_calls()]

    def initialize(self, **kwargs):
        kwargs.setdefault("platform_uid", os.geteuid())
        kwargs.setdefault("bind_owners", self.owners)
        kwargs.setdefault("timeouts", {"docker": 30, "init": 30, "start": 30, "health": 30,
                                       "raw": 30})
        with mock.patch.dict(os.environ,
                             {"PATH": self.bin + ":" + os.environ.get("PATH", "")}):
            return initialize_runtime.initialize(prefix=self.prefix, lab_sh=self.lab_sh,
                                                 **kwargs)

    def initialize_quiet(self, **kwargs):
        """Вызвать подготовку, перехватив и sys.stdout/stderr, и сами fd 1/2 (вывод потомков)."""
        out_path = os.path.join(self.tmp, "stdout.txt")
        err_path = os.path.join(self.tmp, "stderr.txt")
        saved = os.dup(1), os.dup(2)
        out, err = io.StringIO(), io.StringIO()
        with open(out_path, "wb") as out_file, open(err_path, "wb") as err_file:
            os.dup2(out_file.fileno(), 1)
            os.dup2(err_file.fileno(), 2)
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    result = self.initialize(**kwargs)
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os.dup2(saved[0], 1)
                os.dup2(saved[1], 2)
                os.close(saved[0])
                os.close(saved[1])
        with open(out_path, "rb") as handle:
            fd_out = handle.read().decode("utf-8", "replace")
        with open(err_path, "rb") as handle:
            fd_err = handle.read().decode("utf-8", "replace")
        return result, out.getvalue() + fd_out, err.getvalue() + fd_err

    def state_file(self, name):
        return os.path.join(self.state, name)

    def read_state_file(self, name):
        with open(self.state_file(name), encoding="utf-8") as handle:
            return handle.read()

    def mode_of(self, path):
        return stat.S_IMODE(os.lstat(path).st_mode)

    def assert_no_pull_or_build(self):
        for argv in self.docker_calls():
            self.assertEqual(argv[:2], ["image", "inspect"], argv)

    def reset_journals(self):
        for path in (os.path.join(self.runtime, "lab-calls.jsonl"),
                     os.path.join(self.bin, "docker-calls.jsonl")):
            if os.path.exists(path):
                os.unlink(path)

    @contextlib.contextmanager
    def failing_lstat(self, target, error):
        """`os.lstat` падает заданной ошибкой только для `target` (без настоящих прав на temp-FS)."""
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            if os.path.abspath(path) == target:
                raise error
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(initialize_runtime.os, "lstat", lstat):
            yield

    def wait_for_file(self, path, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if os.path.exists(path):
                return True
            time.sleep(0.02)
        return False

    def assert_process_dead(self, pid, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("процесс %d остался жив после отмены/ошибки" % pid)

    # --- основной сценарий ----------------------------------------------
    def test_first_run_prepares_state_bindings_and_raw(self):
        result = self.initialize()
        self.assertEqual(result, {"status": "ready", "init": "performed",
                                  "bindings": "added", "raw": "loaded"})
        self.assertEqual(self.lab_commands(), [["init"], ["start"], ["health"],
                                               ["reset-raw", "--yes"]])
        for call in self.lab_calls():
            self.assertEqual(call["lab_state"], self.state)
        self.assert_no_pull_or_build()
        self.assertEqual([argv[2] for argv in self.docker_calls()],
                         ["clickhouse/clickhouse-server:24.8", "postgres:16",
                          "apache/airflow:2.9.3-python3.11", "caddy:2.8", "neral-lab/bi:1",
                          "neral-lab/loader:1"])
        base = self.read_state_file("base.env")
        self.assertIn("CLICKHOUSE_IMAGE=clickhouse/clickhouse-server:24.8\n", base)
        self.assertIn("LAB_SOLUTION_DAGS=%s\n" % install_runtime.BIND_DIRS["dags"][0], base)
        self.assertIn("LAB_SOLUTION_DBT=%s\n" % install_runtime.BIND_DIRS["dbt"][0], base)
        self.assertEqual(self.mode_of(self.state), install_runtime.PRIVATE_MODE)
        self.assertEqual(self.mode_of(self.work), install_runtime.PRIVATE_MODE)
        for name in ("base.env", "secret.env", "page-password"):
            self.assertEqual(self.mode_of(self.state_file(name)),
                             initialize_runtime.STATE_FILE_MODE, name)
        for name in (initialize_runtime.RAW_INTENT, initialize_runtime.RAW_LOADED,
                     initialize_runtime.STATE_RECORD):
            path = os.path.join(self.work, name)
            self.assertTrue(os.path.isfile(path) and not os.path.islink(path), name)
            self.assertEqual(self.mode_of(path), initialize_runtime.STATE_FILE_MODE, name)
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["raw"], "loaded")
        leftovers = [name for directory in (self.state, self.work)
                     for name in os.listdir(directory) if name.startswith(".initialize-")]
        self.assertEqual(leftovers, [])

    def test_repeat_keeps_secrets_and_does_not_reload_raw(self):
        self.assertEqual(self.initialize()["status"], "ready")
        before = {}
        for name in ("base.env", "secret.env", "page-password"):
            info = os.lstat(self.state_file(name))
            with open(self.state_file(name), "rb") as handle:
                before[name] = (handle.read(), info.st_ino, info.st_mtime_ns)
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        result = self.initialize()
        self.assertEqual(result, {"status": "ready", "init": "skipped",
                                  "bindings": "unchanged", "raw": "already"})
        self.assertEqual(self.lab_commands(), [["start"], ["health"]])
        for name, (content, inode, mtime) in before.items():
            info = os.lstat(self.state_file(name))
            with open(self.state_file(name), "rb") as handle:
                self.assertEqual(handle.read(), content, name)
            self.assertEqual((info.st_ino, info.st_mtime_ns), (inode, mtime), name)

    # --- образы: no implicit pull ---------------------------------------
    def test_missing_image_blocks_before_init(self):
        self.configure_docker({"missing": ["neral-lab/loader:1"]})
        result = self.initialize()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["phase"], "images")
        self.assertIn("neral-lab/loader:1", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        self.assertFalse(os.path.exists(self.state_file("base.env")))
        ingest = os.path.join(self.work, initialize_runtime.RAW_INTENT)
        self.assertFalse(os.path.exists(ingest))
        self.assert_no_pull_or_build()

    def test_image_refs_follow_state_base_env(self):
        self.assertEqual(self.initialize()["status"], "ready")
        base = self.read_state_file("base.env").replace(
            "CLICKHOUSE_IMAGE=clickhouse/clickhouse-server:24.8",
            "CLICKHOUSE_IMAGE=clickhouse/clickhouse-server:24.8@sha256:%s" % ("0" * 64))
        _write(self.state_file("base.env"), base, initialize_runtime.STATE_FILE_MODE)
        self.configure_docker({"missing": ["clickhouse/clickhouse-server:24.8@sha256:%s"
                                           % ("0" * 64)], "other": 9})
        result = self.initialize()
        self.assertEqual(result["phase"], "images")
        self.assertIn("sha256", result["detail"])

    def test_docker_timeout_is_unknown_without_init(self):
        self.configure_docker({"sleep": 30})
        started = time.monotonic()
        result = self.initialize(timeouts={"docker": 1, "init": 30, "start": 30, "health": 30,
                                           "raw": 30})
        self.assertEqual((result["status"], result["phase"]), ("unknown", "images"))
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.lab_commands(), [])

    def test_child_environment_is_minimal(self):
        self.assertEqual(self.initialize()["status"], "ready")
        self.reset_journals()
        canaries = {"LAB_LOADER_IMAGE": "neral-lab/loader:evil",
                    "LAB_BI_BUILDER_IMAGE": "neral-lab/bi-builder:evil",
                    "COMPOSE_PROJECT_NAME": "evil", "COMPOSE_FILE": "/evil.yml",
                    "DOCKER_HOST": "ssh://evil", "DOCKER_CONTEXT": "evil-context",
                    "GIT_TOKEN": "evil-token", "GIT_DIR": "/evil.git",
                    "AWS_SECRET_ACCESS_KEY": "evil", "GATEWAY_TOKEN": "evil"}
        with mock.patch.dict(os.environ, canaries):
            self.assertEqual(self.initialize()["status"], "ready")
        loader = "neral-lab/loader:1"  # значение из созданного init base.env
        self.assertEqual([argv[2] for argv in self.docker_calls()],
                         ["clickhouse/clickhouse-server:24.8", "postgres:16",
                          "apache/airflow:2.9.3-python3.11", "caddy:2.8", "neral-lab/bi:1",
                          loader])
        for call in self.lab_calls():
            self.assertEqual(call["env"]["LAB_STATE"], self.state)
            self.assertEqual(call["env"]["LAB_LOADER_IMAGE"], loader,
                             "образ загрузчика передаётся явно и совпадает с проверенным")
            self.assertTrue(call["env"]["PATH"], "PATH нужен для docker/sed")
            for key in canaries:
                if key == "LAB_LOADER_IMAGE":
                    continue
                self.assertIsNone(call["env"][key], key)

    def test_loader_image_checked_is_the_one_passed_to_runtime(self):
        self.assertEqual(self.initialize()["status"], "ready")
        base = self.read_state_file("base.env").replace(
            "LOADER_IMAGE=neral-lab/loader:1", "LOADER_IMAGE=neral-lab/loader:pinned")
        self.assertIn("LOADER_IMAGE=neral-lab/loader:pinned", base)
        _write(self.state_file("base.env"), base, initialize_runtime.STATE_FILE_MODE)
        self.reset_journals()
        self.assertEqual(self.initialize()["status"], "ready")
        inspected = [argv[2] for argv in self.docker_calls()]
        self.assertIn("neral-lab/loader:pinned", inspected)
        self.assertNotIn("neral-lab/loader:1", inspected,
                         ".env.example не должен подменять проверенный образ загрузчика")
        self.assertEqual({call["env"]["LAB_LOADER_IMAGE"] for call in self.lab_calls()},
                         {"neral-lab/loader:pinned"})

    def test_missing_pinned_loader_blocks_before_any_lab_command(self):
        self.assertEqual(self.initialize()["status"], "ready")
        base = self.read_state_file("base.env").replace(
            "LOADER_IMAGE=neral-lab/loader:1", "LOADER_IMAGE=neral-lab/loader:pinned")
        _write(self.state_file("base.env"), base, initialize_runtime.STATE_FILE_MODE)
        self.configure_docker({"missing": ["neral-lab/loader:pinned"]})
        self.reset_journals()
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "images"))
        self.assertEqual(self.lab_commands(), [])
        self.assert_no_pull_or_build()

    # --- state: полный / отсутствующий / неполный ------------------------
    def test_partial_state_blocks_without_recreating_secrets(self):
        self.assertEqual(self.initialize()["status"], "ready")
        os.unlink(self.state_file("secret.env"))
        base_info = os.lstat(self.state_file("base.env"))
        with open(self.state_file("base.env"), "rb") as handle:
            base_bytes = handle.read()
        password_info = os.lstat(self.state_file("page-password"))
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "state"))
        self.assertIn("secret.env", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        self.assertFalse(os.path.exists(self.state_file("secret.env")))
        with open(self.state_file("base.env"), "rb") as handle:
            self.assertEqual(handle.read(), base_bytes)
        after = os.lstat(self.state_file("base.env"))
        self.assertEqual((after.st_ino, after.st_mtime_ns), (base_info.st_ino,
                                                             base_info.st_mtime_ns))
        self.assertEqual(os.lstat(self.state_file("page-password")).st_mtime_ns,
                         password_info.st_mtime_ns)

    def test_wrong_state_mode_blocks_without_rewrite(self):
        self.assertEqual(self.initialize()["status"], "ready")
        os.chmod(self.state_file("secret.env"), 0o644)
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "state"))
        self.assertIn("неверные права", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        self.assertEqual(self.mode_of(self.state_file("secret.env")), 0o644)

    def test_symlink_page_password_blocks(self):
        self.assertEqual(self.initialize()["status"], "ready")
        outside = os.path.join(self.tmp, "outside-password")
        _write(outside, b"outside\n", 0o600)
        os.unlink(self.state_file("page-password"))
        os.symlink(outside, self.state_file("page-password"))
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        result = self.initialize()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("page-password", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        self.assertTrue(os.path.islink(self.state_file("page-password")))
        with open(outside, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "outside\n")

    def test_missing_secret_key_blocks_and_names_the_key(self):
        self.assertEqual(self.initialize()["status"], "ready")
        text = "".join(line for line in self.read_state_file("secret.env").splitlines(True)
                       if not line.startswith("AIRFLOW_PASSWORD="))
        self.assertNotIn("AIRFLOW_PASSWORD=", text)
        _write(self.state_file("secret.env"), text, initialize_runtime.STATE_FILE_MODE)
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "state"))
        self.assertIn("AIRFLOW_PASSWORD", result["detail"])

    def test_partial_state_after_init_is_failed(self):
        self.configure_lab({"init_partial": True})
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("failed", "init"))
        self.assertEqual(self.lab_commands(), [["init"]])

    # --- bind-параметры решения -----------------------------------------
    def test_existing_binding_is_not_overwritten(self):
        self.assertEqual(self.initialize()["status"], "ready")
        base = self.read_state_file("base.env").replace(
            "LAB_SOLUTION_DAGS=%s\n" % install_runtime.BIND_DIRS["dags"][0],
            "LAB_SOLUTION_DAGS=/srv/lab/work/other\n")
        _write(self.state_file("base.env"), base, initialize_runtime.STATE_FILE_MODE)
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "bindings"))
        self.assertIn("LAB_SOLUTION_DAGS", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        self.assertEqual(self.read_state_file("base.env"), base)

    def test_bindings_are_compatible_with_activation(self):
        self.assertEqual(dict((component, key) for key, component
                              in initialize_runtime.BINDINGS), activate_solution.BIND_ENV)
        for component, (path, uid, gid) in install_runtime.BIND_DIRS.items():
            self.assertEqual(activate_solution.DEFAULT_OWNERS[component], (uid, gid), component)
            self.assertEqual(initialize_runtime.BIND_DIRS[component][0], path)

    # --- установка и bind-каталоги --------------------------------------
    def test_unsafe_bind_dir_mode_blocks_before_init(self):
        path = self.dest(install_runtime.BIND_DIRS["dags"][0])
        os.chmod(path, 0o775)
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "validate"))
        self.assertEqual(self.lab_commands(), [])
        self.assertEqual(self.mode_of(path), 0o775)

    def test_missing_installed_runtime_blocks(self):
        os.unlink(os.path.join(self.runtime, "compose.yml"))
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "validate"))
        self.assertEqual(self.lab_commands(), [])

    # --- подпроцессы: коды, таймауты, lock -------------------------------
    def test_health_failure_is_failed_without_raw_load(self):
        self.configure_lab({"health_exit": 1})
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("failed", "health"))
        self.assertIn("health", result["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.work,
                                                     initialize_runtime.RAW_INTENT)))
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "failed")

    def test_start_timeout_kills_process_group(self):
        self.configure_lab({"start_sleep": 60})
        started = time.monotonic()
        result = self.initialize(timeouts={"docker": 30, "init": 30, "start": 1, "health": 30,
                                           "raw": 30})
        self.assertEqual((result["status"], result["phase"]), ("unknown", "start"))
        self.assertLess(time.monotonic() - started, 20)
        with open(os.path.join(self.runtime, "start-child.pid"), encoding="utf-8") as handle:
            pid = int(handle.read())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("потомок fake lab.sh остался жив после timeout")

    def test_unexpected_error_kills_process_group(self):
        self.configure_lab({"raw_sleep": 60})
        pidfile = os.path.join(self.runtime, "raw-child.pid")
        real_wait = subprocess.Popen.wait
        injected = {"done": False}

        def failing_wait(proc, timeout=None):
            argv = list(proc.args) if isinstance(proc.args, (list, tuple)) else []
            if not injected["done"] and len(argv) > 1 and argv[1] == "reset-raw":
                self.assertTrue(self.wait_for_file(pidfile), "потомок raw не запустился")
                injected["done"] = True
                raise RuntimeError("injected failure")
            return real_wait(proc, timeout=timeout)

        with mock.patch.object(subprocess.Popen, "wait", failing_wait):
            with self.assertRaises(RuntimeError):
                self.initialize()
        self.assertTrue(injected["done"])
        with open(pidfile, encoding="utf-8") as handle:
            self.assert_process_dead(int(handle.read().strip()))
        intent = os.path.join(self.work, initialize_runtime.RAW_INTENT)
        self.assertTrue(os.path.isfile(intent), "intent raw сохраняется при обрыве")
        self.assertFalse(os.path.exists(os.path.join(self.work,
                                                     initialize_runtime.RAW_LOADED)))
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual((record["status"], record["phase"]), ("unknown", "raw"))

    def test_sigterm_during_raw_cancels_and_keeps_intent(self):
        self.configure_lab({"raw_sleep": 60})
        pidfile = os.path.join(self.runtime, "raw-child.pid")
        started = time.monotonic()

        def send_sigterm():
            if self.wait_for_file(pidfile):
                os.kill(os.getpid(), signal.SIGTERM)

        thread = threading.Thread(target=send_sigterm, daemon=True)
        with initialize_runtime._sigterm_cancellation():
            thread.start()
            result = self.initialize()
        thread.join(timeout=10)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((result["status"], result["phase"]), ("unknown", "raw"))
        self.assertIn("отменена", result["detail"])
        self.assertEqual(self.lab_commands(), [["init"], ["start"], ["health"],
                                               ["reset-raw", "--yes"]])
        intent = os.path.join(self.work, initialize_runtime.RAW_INTENT)
        self.assertTrue(os.path.isfile(intent), "intent raw сохраняется при SIGTERM")
        self.assertFalse(os.path.exists(os.path.join(self.work,
                                                     initialize_runtime.RAW_LOADED)))
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual((record["status"], record["phase"]), ("unknown", "raw"))
        with open(pidfile, encoding="utf-8") as handle:
            self.assert_process_dead(int(handle.read().strip()))
        # повтор после отмены — incomplete без повторного raw
        self.reset_journals()
        self.assertEqual(self.initialize()["status"], "incomplete")
        self.assertEqual(self.lab_commands(), [])

    def test_held_lock_blocks_without_commands(self):
        _mkdir(self.state, install_runtime.PRIVATE_MODE)
        _mkdir(self.work, install_runtime.PRIVATE_MODE)
        holder = os.open(os.path.join(self.work, initialize_runtime.LOCK_NAME),
                         os.O_RDWR | os.O_CREAT, initialize_runtime.STATE_FILE_MODE)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "lock"))
        self.assertEqual(self.lab_commands(), [])

    # --- raw: intent, incomplete, явная перезагрузка ---------------------
    def test_raw_failure_leaves_intent_and_no_blind_repeat(self):
        self.configure_lab({"raw_exit": 130})
        first = self.initialize()
        self.assertEqual((first["status"], first["phase"]), ("failed", "raw"))
        self.assertTrue(os.path.isfile(os.path.join(self.work,
                                                    initialize_runtime.RAW_INTENT)))
        self.assertFalse(os.path.exists(os.path.join(self.work,
                                                     initialize_runtime.RAW_LOADED)))
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        second = self.initialize()
        self.assertEqual((second["status"], second["phase"]), ("incomplete", "raw"))
        self.assertIn("--reload-raw", second["detail"])
        self.assertEqual(self.lab_commands(), [])
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "incomplete")

        self.configure_lab({})
        third = self.initialize(reload_raw=True)
        self.assertEqual(third, {"status": "ready", "init": "skipped",
                                 "bindings": "unchanged", "raw": "reloaded"})
        self.assertEqual(self.lab_commands(), [["start"], ["health"],
                                               ["reset-raw", "--yes"]])
        self.assertTrue(os.path.isfile(os.path.join(self.work,
                                                    initialize_runtime.RAW_LOADED)))

    def test_cancelled_raw_load_is_incomplete_too(self):
        self.configure_lab({"raw_exit": 130})
        self.assertEqual(self.initialize()["status"], "failed")
        os.unlink(os.path.join(self.runtime, "lab-calls.jsonl"))
        self.assertEqual(self.initialize()["status"], "incomplete")
        self.assertEqual(self.lab_commands(), [])

    def test_unsafe_or_broken_raw_markers_are_refused(self):
        self.assertEqual(self.initialize()["status"], "ready")
        loaded = os.path.join(self.work, initialize_runtime.RAW_LOADED)
        intent = os.path.join(self.work, initialize_runtime.RAW_INTENT)
        with open(loaded, "rb") as handle:
            valid_loaded = handle.read()
        self.assertRegex(valid_loaded.decode(), initialize_runtime.RAW_LOADED_RE)
        cases = {
            "mode": (lambda: os.chmod(loaded, 0o644), "права"),
            "empty": (lambda: _write(loaded, b"", initialize_runtime.STATE_FILE_MODE),
                      "испорчен"),
            "garbage": (lambda: _write(loaded, b"loaded=garbage\n",
                                       initialize_runtime.STATE_FILE_MODE), "испорчен"),
            "symlink": (lambda: (os.unlink(loaded), os.symlink(intent, loaded)), "symlink"),
        }
        for name, (mutate, expected) in cases.items():
            with self.subTest(marker=name):
                if os.path.lexists(loaded):
                    os.unlink(loaded)
                _write(loaded, valid_loaded, initialize_runtime.STATE_FILE_MODE)
                mutate()
                self.reset_journals()
                result = self.initialize()
                self.assertEqual((result["status"], result["phase"]), ("blocked", "state"),
                                 (name, result))
                self.assertIn(expected, result["detail"], name)
                self.assertEqual(self.lab_commands(), [], name)
                self.assertTrue(os.path.lexists(loaded), "маркер не удаляется молча")

        # intent без маркера: битый intent не превращается в `new` (нелепый повтор raw)
        os.unlink(loaded)
        _write(intent, b"started=garbage\n", initialize_runtime.STATE_FILE_MODE)
        result = self.initialize()
        self.assertEqual((result["status"], result["phase"]), ("blocked", "state"))
        self.assertIn("raw-intent", result["detail"])
        self.assertEqual(self.lab_commands(), [])

    def test_reload_raw_after_done_is_refused_without_reset(self):
        self.assertEqual(self.initialize()["status"], "ready")
        self.reset_journals()
        loaded = os.path.join(self.work, initialize_runtime.RAW_LOADED)
        before = os.lstat(loaded)
        with open(loaded, "rb") as handle:
            content = handle.read()
        result = self.initialize(reload_raw=True)
        self.assertEqual((result["status"], result["phase"]), ("blocked", "raw"))
        self.assertIn("--reload-raw", result["detail"])
        self.assertIn("raw-loaded", result["detail"])
        self.assertEqual(self.lab_commands(), [])
        after = os.lstat(loaded)
        with open(loaded, "rb") as handle:
            self.assertEqual(handle.read(), content)
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        with open(os.path.join(self.work, initialize_runtime.STATE_RECORD),
                  encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "blocked")

    # --- ошибки проверки объекта: только отсутствие означает absent ---
    def test_lstat_only_missing_object_is_absence(self):
        missing = os.path.join(self.tmp, "no-such-object")
        self.assertIsNone(initialize_runtime._lstat(missing, "объект", "state"))
        for name, error in (("EACCES", PermissionError(errno.EACCES, "synthetic")),
                            ("EIO", OSError(errno.EIO, "synthetic"))):
            with self.subTest(error=name):
                with mock.patch.object(initialize_runtime.os, "lstat", side_effect=error):
                    with self.assertRaises(initialize_runtime.PrepareError) as caught:
                        initialize_runtime._lstat(missing, "объект", "state")
                self.assertEqual((caught.exception.status, caught.exception.phase),
                                 ("blocked", "state"))
                self.assertEqual(str(caught.exception), "не удалось проверить объект")

    def test_stat_error_blocks_before_init_and_reset(self):
        targets = {
            "state-dir": lambda: self.state,
            "state-file": lambda: self.state_file("base.env"),
            "raw-intent": lambda: os.path.join(self.work, initialize_runtime.RAW_INTENT),
            "raw-loaded": lambda: os.path.join(self.work, initialize_runtime.RAW_LOADED),
        }
        for case, target_of in targets.items():
            for name, make_error in (("EACCES", lambda: PermissionError(errno.EACCES,
                                                                       "synthetic")),
                                     ("EIO", lambda: OSError(errno.EIO, "synthetic"))):
                with self.subTest(case=case, error=name):
                    shutil.rmtree(self.state, ignore_errors=True)
                    self.assertEqual(self.initialize()["status"], "ready")
                    # недоступный маркер не должен выглядеть отсутствующим: intent без маркера
                    # (иначе `new` и слепой `reset-raw`) и подтверждённая загрузка (иначе повтор).
                    if case == "raw-intent":
                        os.unlink(os.path.join(self.work, initialize_runtime.RAW_LOADED))
                    elif case == "raw-loaded":
                        os.unlink(os.path.join(self.work, initialize_runtime.RAW_INTENT))
                    self.reset_journals()
                    target = target_of()
                    error = make_error()
                    with self.failing_lstat(target, error):
                        result = self.initialize()
                    self.assertEqual((result["status"], result["phase"]),
                                     ("blocked", "state"), result)
                    self.assertIn("не удалось проверить", result["detail"])
                    self.assertNotIn("synthetic", result["detail"])
                    self.assertNotIn(target, result["detail"])
                    self.assertEqual(self.lab_commands(), [], case)
                    self.assertEqual(self.docker_calls(), [], case)
                    self.assertTrue(os.path.lexists(target), "объект не удаляется при отказе")

    # --- секреты и вывод ------------------------------------------------
    def test_no_secret_values_or_subprocess_output_leak(self):
        result, out, err = self.initialize_quiet()
        self.assertEqual(result["status"], "ready")
        self.assertEqual((out, err), ("", ""))
        self.assertNotIn(SECRET_VALUE_PREFIX, json.dumps(result, ensure_ascii=False))
        self.assertNoTraceback(result)

    def test_failure_reports_are_free_of_secrets(self):
        self.configure_lab({"raw_exit": 130})
        result, out, err = self.initialize_quiet()
        self.assertEqual(result["status"], "failed")
        self.assertEqual((out, err), ("", ""))
        self.assertNotIn(SECRET_VALUE_PREFIX, json.dumps(result, ensure_ascii=False))
        self.assertNoTraceback(result)

    def assertNoTraceback(self, result):
        self.assertNotIn("Traceback", json.dumps(result, ensure_ascii=False))

    # --- контракт: ключи, manifest, root ---------------------------------
    def test_required_keys_match_env_example_blocks(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "runtime", ".env.example"),
                  encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        blocks, current = {}, None
        for line in lines:
            if line.startswith("# --- "):
                current = line[6:].split()[0]
                blocks[current] = []
                continue
            if current and line.strip() and not line.startswith("#"):
                blocks[current].append(line.split("=", 1)[0])
        self.assertEqual(sorted(blocks["образы"]),
                         sorted(initialize_runtime.REQUIRED_IMAGES
                                + initialize_runtime.NOT_REQUIRED_IMAGES))
        self.assertEqual(sorted(blocks["секреты"]), sorted(initialize_runtime.REQUIRED_SECRETS))

    def test_installer_manifest_contains_initialize_script(self):
        self.assertIn("initialize_runtime", install_runtime.SCRIPT_NAMES)
        self.assertEqual(install_runtime.SCRIPT_NAMES,
                         tuple(sorted(install_runtime.SCRIPT_NAMES)))
        expected = ("lab/scripts/initialize_runtime.py",
                    install_runtime.SCRIPTS_ROOT + "/initialize_runtime.py",
                    install_runtime.SCRIPT_MODE)
        self.assertIn(expected, install_runtime.PLATFORM_FILES)
        source = os.path.join(install_runtime._default_source_root(), expected[0])
        self.assertTrue(os.path.isfile(source) and not os.path.islink(source))

    def test_main_requires_root_and_does_not_run_preparation(self):
        with mock.patch.object(initialize_runtime.os, "geteuid", return_value=1000), \
                mock.patch.object(initialize_runtime, "initialize") as prepare, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = initialize_runtime.main(["--reload-raw"])
        self.assertEqual(code, initialize_runtime.EXIT_CODES["blocked"])
        self.assertIn("root", err.getvalue())
        prepare.assert_not_called()

    def test_exit_codes_cover_every_status(self):
        self.assertEqual(sorted(initialize_runtime.EXIT_CODES),
                         sorted(initialize_runtime.STATUSES))
        self.assertEqual(initialize_runtime.EXIT_CODES["ready"], 0)


if __name__ == "__main__":
    unittest.main()
