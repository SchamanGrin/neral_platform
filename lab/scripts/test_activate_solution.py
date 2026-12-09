"""Локальные тесты активации доставленного release (stdlib unittest, настоящая ФС, инертные fake
lab.sh/docker).

Docker, Airflow, dbt и chown контейнерным uid здесь не запускаются: `lab.sh` и `docker`
подменяются инертными процессами, решения инертные, содержимое не исполняется. uid bind-каталогов
в тестах — текущий euid (настоящий chown 50000/10001 не проверяется). Настоящие ВМ/SSH/облако в
этих тестах не участвуют.
"""

import contextlib
import fcntl
import hashlib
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
import activate_solution  # noqa: E402
import receive_solution  # noqa: E402

ASSIGNMENT = "retail-demo"
SHA = "a" * 40
SHA2 = "b" * 40
SHA3 = "c" * 40

FAKE_LAB = r'''#!/usr/bin/env python3
"""Инертный fake lab.sh: журнал вызовов и заданные коды/задержки; к Docker не обращается."""
import json
import os
import subprocess
import sys
import time

base = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(base, "lab-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
argv = sys.argv[1:]
cmd = argv[0] if argv else ""
with open(os.path.join(base, "lab-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"cmd": cmd, "argv": argv,
                             "lab_state": os.environ.get("LAB_STATE")}) + "\n")
mode = config.get(cmd, {})
if mode.get("spawn"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open(os.path.join(base, cmd + ".pid"), "w", encoding="utf-8") as handle:
        handle.write(str(child.pid))
    time.sleep(30)
if mode.get("sleep"):
    time.sleep(mode["sleep"])
sys.exit(int(mode.get("exit", 0)))
'''

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Инертный fake docker: журнал argv и заданный код для `compose ... exec -T <service>`."""
import json
import os
import sys

base = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(base, "docker-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv}) + "\n")
with open(os.path.join(base, "docker-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
service = argv[argv.index("-T") + 1] if "-T" in argv else ""
code = config.get(service, config.get("default", 0))
sys.exit(int(code))
'''


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="activate-test-"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mirror_root = self.tmp / "snapshots"
        _mkdir(self.mirror_root, 0o700)
        self.runtime = self.tmp / "runtime"
        _mkdir(self.runtime, 0o700)
        self.lab_state = self.runtime / "state"
        _mkdir(self.lab_state, 0o700)
        self.lab_sh = self.runtime / "lab.sh"
        _write(self.lab_sh, FAKE_LAB.encode(), 0o755)
        _write(self.runtime / "compose.yml", b"services: {}\n", 0o644)
        self.bin = self.tmp / "bin"
        _mkdir(self.bin, 0o700)
        self.docker = self.bin / "docker"
        _write(self.docker, FAKE_DOCKER.encode(), 0o755)
        self.work = self.tmp / "work"
        self.dags_dir = self.work / "dags"
        self.dbt_dir = self.work / "dbt"
        _mkdir(self.work, 0o755)
        _mkdir(self.dags_dir, 0o755)
        _mkdir(self.dbt_dir, 0o755)
        self.state = self.tmp / "state"
        _mkdir(self.state, 0o700)
        self.owners = {"dags": (os.geteuid(), os.getegid()),
                       "dbt": (os.geteuid(), os.getegid())}
        self.base_env = ("CLICKHOUSE_IMAGE=clickhouse/clickhouse-server:24.8\n"
                         "LAB_SOLUTION_DAGS=%s\nLAB_SOLUTION_DBT=%s\n"
                         % (self.dags_dir, self.dbt_dir))
        _write(self.lab_state / "base.env", self.base_env.encode(), 0o600)
        _write(self.lab_state / "secret.env", b"CLICKHOUSE_CANDIDATE_PASSWORD='x'\n", 0o600)
        self.configure_lab({})
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})

    # --- окружение -------------------------------------------------------
    def configure_lab(self, config):
        _write(self.runtime / "lab-config.json", json.dumps(config).encode(), 0o600)

    def configure_docker(self, config):
        _write(self.bin / "docker-config.json", json.dumps(config).encode(), 0o600)

    def lab_calls(self):
        path = self.runtime / "lab-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def docker_calls(self):
        path = self.bin / "docker-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def clear_calls(self):
        for path in (self.runtime / "lab-calls.jsonl", self.bin / "docker-calls.jsonl"):
            if path.exists():
                path.unlink()

    def make_release(self, sha, files):
        assignment_dir = self.mirror_root / ASSIGNMENT
        if not assignment_dir.exists():
            _mkdir(assignment_dir, 0o700)
        release = assignment_dir / sha
        _mkdir(release, 0o700)
        items = []
        for rel, data in sorted(files.items()):
            raw = data if isinstance(data, bytes) else data.encode("utf-8")
            target = release / rel
            _mkdir(target.parent, 0o700)
            _write(target, raw, 0o600)
            items.append({"path": rel, "size": len(raw),
                          "sha256": hashlib.sha256(raw).hexdigest()})
        total = sum(item["size"] for item in items)
        header = {"assignment_id": ASSIGNMENT, "commit": sha, "files": items,
                  "total_bytes": total, "total_files": len(items)}
        _write(release / "manifest.json", receive_solution._manifest_bytes(header), 0o600)
        return release

    def manifest_path(self, sha=SHA):
        return self.mirror_root / ASSIGNMENT / sha / "manifest.json"

    def state_doc(self):
        path = self.state / ASSIGNMENT / "deploy.json"
        self.assertTrue(path.exists(), "state активации не записан")
        return json.loads(path.read_text(encoding="utf-8"))

    def activate(self, sha=SHA, components="dags,dbt,bi", timeouts=None):
        return activate_solution.activate_release(
            ASSIGNMENT, sha, str(self.mirror_root), str(self.runtime), str(self.lab_state),
            str(self.state), components, owners=self.owners,
            timeouts=timeouts, lab_sh=str(self.lab_sh), docker_binary=str(self.docker))

    def full_files(self, marker="one"):
        return {
            "airflow/dags/etl.py": "print('dags %s')\n" % marker,
            "dbt/dbt_project.yml": "name: retail\nversion: '1.0'\n",
            "dbt/models/orders.sql": "select %r as marker\n" % marker,
            "bi/api/main.py": "print('bi %s')\n" % marker,
            "bi/frontend/index.html": "<div id='root'></div>\n",
            "bi/frontend/src/App.tsx": "export default function App() { return null }\n",
        }


def _mkdir(path, mode):
    """Создать каталог и всех отсутствующих родителей с одной и той же точной модой."""
    missing = []
    current = Path(path)
    while not current.exists():
        missing.append(current)
        current = current.parent
    for item in reversed(missing):
        item.mkdir()
        os.chmod(item, mode)
    os.chmod(path, mode)


def _write(path, data, mode):
    Path(path).write_bytes(data)
    os.chmod(path, mode)


class MainScenarioTest(Fixture):
    def test_activation_copies_components_and_runs_technical_checks(self):
        self.make_release(SHA, self.full_files())
        # прежний код и сгенерированное контейнерами в рабочих каталогах
        _write(self.dags_dir / "old_dag.py", b"old\n", 0o644)
        _mkdir(self.dags_dir / "__pycache__", 0o755)
        _write(self.dags_dir / "__pycache__" / "etl.pyc", b"cache\n", 0o644)
        _mkdir(self.dbt_dir / "models", 0o755)
        _write(self.dbt_dir / "models" / "old.sql", b"old\n", 0o644)
        _mkdir(self.dbt_dir / "target", 0o755)
        _write(self.dbt_dir / "target" / "run.txt", b"generated\n", 0o644)

        result = self.activate(components="dags,dbt,bi")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["deployed_sha"], SHA)
        doc = self.state_doc()
        self.assertEqual(doc["status"], "ready")
        self.assertEqual(doc["attempted_sha"], SHA)
        self.assertEqual(doc["deployed_sha"], SHA)
        self.assertEqual(doc["components"], {"dags": "updated", "dbt": "updated", "bi": "deployed"})
        # содержимое разложено внутрь тех же bind-каталогов, чужие файлы убраны
        self.assertEqual((self.dags_dir / "etl.py").read_text(), "print('dags one')\n")
        self.assertFalse((self.dags_dir / "old_dag.py").exists())
        self.assertTrue((self.dags_dir / "__pycache__" / "etl.pyc").exists())
        self.assertEqual((self.dbt_dir / "dbt_project.yml").read_text(),
                         "name: retail\nversion: '1.0'\n")
        self.assertFalse((self.dbt_dir / "models" / "old.sql").exists())
        self.assertTrue((self.dbt_dir / "target" / "run.txt").exists())
        for path in (self.dags_dir / "etl.py", self.dbt_dir / "dbt_project.yml"):
            info = os.lstat(path)
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o644)
            self.assertEqual(info.st_uid, os.geteuid())
        commands = [call["cmd"] for call in self.lab_calls()]
        self.assertEqual(commands, ["stop", "start", "health", "dbt", "bi-deploy", "health"])
        dbt_call = [call for call in self.lab_calls() if call["cmd"] == "dbt"][0]
        self.assertEqual(dbt_call["argv"], ["dbt", "--", "parse", "--project-dir", "/solution"])
        bi_call = [call for call in self.lab_calls() if call["cmd"] == "bi-deploy"][0]
        self.assertTrue(bi_call["argv"][1].endswith("/" + SHA + "/bi"))
        for call in self.lab_calls():
            self.assertEqual(call["lab_state"], str(self.lab_state))
        docker = self.docker_calls()
        services = [call["argv"][call["argv"].index("-T") + 1] for call in docker]
        # BI развёртывается штатным bi-deploy: нейтральность не проверяется, DagBag-чек — только DAG
        self.assertEqual(services, ["airflow-scheduler"])
        dag_argv = [call["argv"] for call in docker if "airflow-scheduler" in call["argv"]][0]
        self.assertIn(activate_solution.DAG_CHECK_CODE, dag_argv)
        self.assertTrue(any(item.endswith("/compose.yml") for item in dag_argv), dag_argv)
        self.assertTrue(any(item.endswith("/base.env") for item in dag_argv), dag_argv)
        self.assertTrue(any(item.endswith("/secret.env") for item in dag_argv), dag_argv)
        for argv in [call["argv"] for call in docker]:
            joined = " ".join(argv)
            self.assertNotIn("etl.py", joined)
            self.assertNotIn("orders.sql", joined)
        for call in self.lab_calls():
            self.assertNotIn("reset-raw", call["argv"])
            self.assertNotIn("destroy", call["argv"])
            self.assertNotIn("down", call["argv"])

    def test_repeat_same_sha_rechecks_without_copying(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n", "dbt/dbt_project.yml": "name: x\n"})
        self.activate(components="dags,dbt")
        marker = self.tmp / "outside-marker"
        self.clear_calls()
        result = self.activate(components="dags,dbt")
        self.assertEqual(result["status"], "ready")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "ready")
        self.assertEqual(doc["deployed_sha"], SHA)
        commands = [call["cmd"] for call in self.lab_calls()]
        self.assertEqual(commands, ["health", "dbt"])
        self.assertFalse(marker.exists())
        self.assertEqual((self.dags_dir / "etl.py").read_text(), "print(1)\n")

    def test_new_sha_replaces_code_and_keeps_generated_data(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n", "dbt/models/a.sql": "select 1\n"})
        self.activate(components="dags,dbt")
        _mkdir(self.dbt_dir / "target", 0o755)
        _write(self.dbt_dir / "target" / "run.txt", b"generated\n", 0o644)
        self.make_release(SHA2, {"airflow/dags/etl.py": "print(2)\n", "dbt/models/b.sql": "select 2\n"})
        self.clear_calls()
        result = self.activate(sha=SHA2, components="dags,dbt")
        self.assertEqual(result["deployed_sha"], SHA2)
        self.assertEqual((self.dags_dir / "etl.py").read_text(), "print(2)\n")
        self.assertFalse((self.dbt_dir / "models" / "a.sql").exists())
        self.assertTrue((self.dbt_dir / "models" / "b.sql").exists())
        self.assertTrue((self.dbt_dir / "target" / "run.txt").exists())
        self.assertEqual(self.state_doc()["deployed_sha"], SHA2)

    def test_absent_components_are_cleared_from_bind_dirs(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,dbt,bi")
        _mkdir(self.dbt_dir / "target", 0o755)
        _write(self.dbt_dir / "target" / "run.txt", b"generated\n", 0o644)
        self.make_release(SHA2, {"bi/api/main.py": "print('bi two')\n",
                                 "bi/frontend/index.html": "<div id='root'></div>\n"})
        self.clear_calls()
        result = self.activate(sha=SHA2, components="bi")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["components"],
                         {"dags": "absent", "dbt": "absent", "bi": "deployed"})
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertFalse((self.dbt_dir / "dbt_project.yml").exists())
        self.assertTrue((self.dbt_dir / "target" / "run.txt").exists())
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["stop", "start", "health", "bi-deploy", "health"])

    def test_component_failure_sets_deploy_failed_then_fixed_sha_ready(self):
        self.make_release(SHA, self.full_files("one"))
        self.activate(components="dags,dbt,bi")
        self.make_release(SHA2, self.full_files("two"))
        self.configure_lab({"dbt": {"exit": 1}})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA2, components="dags,dbt,bi")
        self.assertEqual(caught.exception.step, "dbt_check")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["step"], "dbt_check")
        self.assertEqual(doc["attempted_sha"], SHA2)
        self.assertEqual(doc["deployed_sha"], SHA)
        self.assertTrue(doc["partial"])
        self.configure_lab({})
        self.make_release(SHA3, self.full_files("three"))
        result = self.activate(sha=SHA3, components="dags,dbt,bi")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.state_doc()["deployed_sha"], SHA3)

    def test_dag_import_error_sets_deploy_failed_without_bi(self):
        self.make_release(SHA, self.full_files())
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags,dbt,bi")
        self.assertEqual(caught.exception.step, "dag_check")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["step"], "dag_check")
        self.assertTrue(doc["partial"])
        self.assertNotIn("bi-deploy", [call["cmd"] for call in self.lab_calls()])

    def test_selected_absent_component_refused_before_commands(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags,dbt")
        self.assertEqual(caught.exception.step, "precheck")
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertIsNone(doc["deployed_sha"])

    def test_release_tamper_is_refused_before_any_command(self):
        release = self.make_release(SHA, self.full_files())
        _write(release / "airflow" / "dags" / "etl.py", b"tampered\n", 0o600)
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags,dbt,bi")
        self.assertEqual(caught.exception.step, "release_verify")
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])
        self.assertEqual(self.state_doc()["status"], "deploy_failed")

    def test_release_wrong_mode_is_refused(self):
        release = self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        os.chmod(release / "airflow" / "dags" / "etl.py", 0o644)
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertEqual(caught.exception.step, "release_verify")
        self.assertEqual(self.lab_calls(), [])


class BiTransitionTest(Fixture):
    def test_bi_block_refusal_keeps_pending_components(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,bi")
        self.make_release(SHA2, self.full_files("two"))
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA2, components="dags,bi")
        self.assertEqual(caught.exception.step, "dag_check")
        self.assertEqual(self.state_doc()["touched"], ["dags"])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        self.clear_calls()
        self.make_release(SHA3, {"airflow/dags/etl.py": "print(3)\n"})

        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA3, components="dags")

        self.assertEqual(caught.exception.step, "precheck")
        doc = self.state_doc()
        self.assertEqual(doc["blocked"], activate_solution.BLOCKED_MISSING_BI_RESET)
        self.assertEqual(doc["touched"], ["dags"])
        self.assertEqual(self.lab_calls(), [])

    def test_previous_bi_blocks_release_without_bi_before_mutations(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,dbt,bi")
        self.make_release(SHA2, {"airflow/dags/etl.py": "print(2)\n", "dbt/dbt_project.yml": "name: x\n"})
        self.clear_calls()
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA2, components="dags,dbt")
        self.assertEqual(caught.exception.step, "precheck")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["blocked"], activate_solution.BLOCKED_MISSING_BI_RESET)
        self.assertEqual(doc["deployed_sha"], SHA)
        self.assertFalse(doc["partial"])
        self.assertEqual(doc["components"]["bi"], "deployed")
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])

    def test_first_deploy_without_bi_requires_confirmed_neutral_runtime(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.configure_docker({"bi": 1, "airflow-scheduler": 0})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertEqual(caught.exception.step, "bi_neutral_check")
        doc = self.state_doc()
        self.assertEqual(doc["blocked"], activate_solution.BLOCKED_MISSING_BI_RESET)
        self.assertEqual(self.lab_calls(), [])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        result = self.activate(components="dags")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.state_doc()["components"]["bi"], "neutral")
        self.assertNotIn("bi-deploy", [call["cmd"] for call in self.lab_calls()])


class PartialTrackingTest(Fixture):
    """После failed/unknown/deploying старый код не выдаётся за содержимое новой версии."""

    def test_pending_touched_survives_intermediate_precheck_refusals(self):
        self.make_release(SHA, self.full_files())
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertEqual(caught.exception.step, "dag_check")
        self.assertEqual(self.state_doc()["touched"], ["dags"])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        self.clear_calls()
        # отказ release_verify (release не доставлен) до мутаций
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA3, components="")
        self.assertEqual(caught.exception.step, "release_verify")
        self.assertEqual(self.state_doc()["touched"], ["dags"])
        # отказ precheck (выбранный компонент отсутствует в release) до мутаций
        self.make_release(SHA3, {"airflow/dags/etl.py": "print('c')\n"})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA3, components="dbt")
        self.assertEqual(caught.exception.step, "precheck")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["touched"], ["dags"])
        self.assertTrue(doc["partial"])
        self.assertIsNone(doc["deployed_sha"])
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])
        # новая версия без компонентов обязана убрать нереконсилированный код DAG
        self.make_release(SHA2, {})

        result = self.activate(sha=SHA2, components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(result["components"]["dags"], "absent")
        self.assertEqual(self.state_doc()["touched"], [])
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["stop", "start", "health"])

    def test_cancel_before_first_mutation_keeps_pending_components(self):
        self.make_release(SHA, self.full_files())
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError):
            self.activate(components="dags")
        self.assertEqual(self.state_doc()["touched"], ["dags"])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        self.make_release(SHA2, self.full_files("two"))
        state_path = self.state / ASSIGNMENT / "deploy.json"
        seen = []
        original = activate_solution._run_lab

        def cancel(lab_sh, lab_state, args, timeout, step):
            if args and args[0] == "stop":
                # так выглядит state в момент SIGKILL: до первой мутации, `deploying`
                seen.append(json.loads(state_path.read_text(encoding="utf-8")))
                raise KeyboardInterrupt()
            return original(lab_sh, lab_state, args, timeout, step)

        with mock.patch.object(activate_solution, "_run_lab", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                self.activate(sha=SHA2, components="dags")

        doc = self.state_doc()
        self.assertEqual(doc["status"], "unknown")
        self.assertEqual(doc["attempted_sha"], SHA2)
        self.assertEqual(doc["touched"], ["dags"])
        self.assertEqual(seen[0]["status"], "deploying")
        self.assertEqual(seen[0]["touched"], ["dags"])
        self.clear_calls()
        self.make_release(SHA3, {})

        result = self.activate(sha=SHA3, components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(os.listdir(self.dags_dir), [])


class StateWriteErrorTest(Fixture):
    def test_state_write_error_keeps_previous_pending_on_disk(self):
        self.make_release(SHA, self.full_files())
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError):
            self.activate(components="dags")
        self.assertEqual(self.state_doc()["touched"], ["dags"])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        # отказ precheck пишет state: если запись не удалась, неопределённость остаётся на диске
        with mock.patch.object(activate_solution, "_write_state",
                               side_effect=activate_solution.ActivationError("нет записи state")):
            with self.assertRaises(activate_solution.ActivationError) as caught:
                self.activate(sha=SHA3, components="")
        self.assertIn("нет записи state", str(caught.exception))
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["touched"], ["dags"])

    def test_failed_partial_copy_is_not_claimed_ready_by_next_empty_release(self):
        self.make_release(SHA, self.full_files())
        self.configure_docker({"bi": 0, "airflow-scheduler": 1})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertEqual(caught.exception.step, "dag_check")
        # копия DAG уже сделана, но активация не подтверждена
        self.assertTrue((self.dags_dir / "etl.py").exists())
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["touched"], ["dags"])
        self.assertIsNone(doc["deployed_sha"])
        self.configure_docker({"bi": 0, "airflow-scheduler": 0})
        self.make_release(SHA2, {})
        self.clear_calls()

        result = self.activate(sha=SHA2, components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(result["components"],
                         {"dags": "absent", "dbt": "skipped", "bi": "neutral"})
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["stop", "start", "health"])

    def test_previous_ready_then_failed_other_component_then_next_without(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.activate(components="dags")
        self.make_release(SHA2, {"airflow/dags/etl.py": "print(2)\n",
                                 "dbt/dbt_project.yml": "name: two\n"})
        self.configure_lab({"dbt": {"exit": 1}})
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA2, components="dbt")
        self.assertEqual(caught.exception.step, "dbt_check")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["deployed_sha"], SHA)
        self.assertEqual(doc["touched"], ["dags", "dbt"])
        self.assertTrue((self.dbt_dir / "dbt_project.yml").exists())
        self.configure_lab({})
        self.make_release(SHA3, {})
        self.clear_calls()

        result = self.activate(sha=SHA3, components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["components"],
                         {"dags": "absent", "dbt": "absent", "bi": "neutral"})
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(os.listdir(self.dbt_dir), [])

    def test_cancelled_attempt_tracks_component_and_repeat_recovers(self):
        self.make_release(SHA, self.full_files())
        original = activate_solution._run_lab

        def cancel(lab_sh, lab_state, args, timeout, step):
            if args and args[0] == "health":
                raise KeyboardInterrupt()
            return original(lab_sh, lab_state, args, timeout, step)

        with mock.patch.object(activate_solution, "_run_lab", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                self.activate(components="dags")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "unknown")
        self.assertEqual(doc["touched"], ["dags"])
        self.assertTrue((self.dags_dir / "etl.py").exists())
        self.clear_calls()

        result = self.activate(components="dags")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.state_doc()["deployed_sha"], SHA)
        self.assertIn("stop", [call["cmd"] for call in self.lab_calls()])

    def test_code_reappeared_in_absent_component_is_removed(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.activate(components="dags")
        self.activate(components="")
        self.assertEqual(self.state_doc()["components"]["dags"], "absent")
        _write(self.dags_dir / "stale.py", b"print('stale')\n", 0o644)

        result = self.activate(components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(result["components"]["dags"], "absent")

    def test_leftover_deploying_state_is_reconciled_before_ready(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.activate(components="dags")
        state_path = self.state / ASSIGNMENT / "deploy.json"
        doc = json.loads(state_path.read_text(encoding="utf-8"))
        # так выглядит state после SIGKILL: активация не завершилась, `deployed_sha` прежний
        doc["status"] = "deploying"
        doc["step"] = "copy_dags"
        doc["touched"] = ["dags"]
        doc["partial"] = True
        _write(state_path, json.dumps(doc).encode(), 0o600)
        self.make_release(SHA2, {})
        self.clear_calls()

        result = self.activate(sha=SHA2, components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(result["components"],
                         {"dags": "absent", "dbt": "skipped", "bi": "neutral"})


class RepeatVerificationTest(Fixture):
    """Повтор того же SHA не выдаётся за ready, если рабочий код разошёлся с release."""

    def test_repeat_does_not_accept_symlink_in_absent_component(self):
        outside = self.tmp / "outside"
        _mkdir(outside, 0o700)
        _write(outside / "marker.txt", b"marker\n", 0o600)
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.activate(components="dags")
        self.activate(components="")
        self.assertEqual(self.state_doc()["components"]["dags"], "absent")
        # в убранном компоненте появился symlink: дерево не подтверждается — это не пустой каталог
        os.symlink(outside, self.dags_dir / "link")
        self.clear_calls()

        result = self.activate(components="")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["components"]["dags"], "absent")
        self.assertEqual(os.listdir(self.dags_dir), [])
        self.assertEqual(sorted(os.listdir(outside)), ["marker.txt"])
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["stop", "start", "health"])

    def test_repeat_repairs_modified_missing_and_extra_working_files(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,dbt,bi")
        _write(self.dags_dir / "etl.py", b"changed inert data\n", 0o644)
        os.unlink(self.dbt_dir / "models" / "orders.sql")
        _write(self.dbt_dir / "models" / "extra.sql", b"select 1\n", 0o644)
        self.clear_calls()

        result = self.activate(components="dags,dbt,bi")

        self.assertEqual(result["status"], "ready")
        self.assertEqual((self.dags_dir / "etl.py").read_text(), "print('dags one')\n")
        self.assertTrue((self.dbt_dir / "models" / "orders.sql").exists())
        self.assertFalse((self.dbt_dir / "models" / "extra.sql").exists())
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["stop", "start", "health", "dbt", "bi-deploy", "health"])

    def test_repeat_redeploys_same_bi_release_and_ignores_generated_entries(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,dbt,bi")
        _mkdir(self.dags_dir / "__pycache__", 0o755)
        _write(self.dags_dir / "__pycache__" / "etl.pyc", b"cache\n", 0o644)
        _mkdir(self.dbt_dir / "target", 0o755)
        _write(self.dbt_dir / "target" / "run.txt", b"generated\n", 0o644)
        self.clear_calls()

        result = self.activate(components="dags,dbt,bi")

        self.assertEqual(result["status"], "ready")
        self.assertEqual([call["cmd"] for call in self.lab_calls()],
                         ["health", "dbt", "bi-deploy", "health"])
        bi_call = [call for call in self.lab_calls() if call["cmd"] == "bi-deploy"][0]
        self.assertTrue(bi_call["argv"][1].endswith("/" + SHA + "/bi"))
        self.assertTrue((self.dbt_dir / "target" / "run.txt").exists())


class ReservedEntryTest(Fixture):
    """Сгенерированные каталоги и symlink не пропускают запись за пределы bind-каталога."""

    def test_release_path_inside_generated_dir_refused_without_outside_write(self):
        outside = self.tmp / "outside"
        _mkdir(outside, 0o700)
        _write(outside / "marker.txt", b"marker\n", 0o600)
        _mkdir(self.dbt_dir / "target", 0o755)
        # вложенная ссылка в сохраняемом target указывает наружу; путь release глубже ссылки
        os.symlink(outside, self.dbt_dir / "target" / "models")
        self.make_release(SHA, {"dbt/target/models/deep/x.sql": "select 1\n"})

        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dbt")

        self.assertEqual(caught.exception.step, "precheck")
        self.assertEqual(sorted(os.listdir(outside)), ["marker.txt"])
        self.assertEqual(self.lab_calls(), [])

    def test_generated_dir_replaced_by_symlink_refused(self):
        outside = self.tmp / "outside"
        _mkdir(outside, 0o700)
        _write(outside / "marker.txt", b"marker\n", 0o600)
        os.symlink(outside, self.dbt_dir / "target")
        self.make_release(SHA, {"dbt/dbt_project.yml": "name: x\n"})

        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dbt")

        self.assertEqual(caught.exception.step, "copy_dbt")
        self.assertEqual(sorted(os.listdir(outside)), ["marker.txt"])
        self.assertEqual(self.state_doc()["status"], "deploy_failed")

    def test_symlinked_subdirectory_in_bind_dir_is_not_followed(self):
        outside = self.tmp / "outside"
        _mkdir(outside, 0o700)
        _write(outside / "marker.txt", b"marker\n", 0o600)
        os.symlink(outside, self.dbt_dir / "models")
        self.make_release(SHA, {"dbt/models/orders.sql": "select 1\n"})

        result = self.activate(components="dbt")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(sorted(os.listdir(outside)), ["marker.txt"])
        self.assertEqual((self.dbt_dir / "models" / "orders.sql").read_text(), "select 1\n")


class StateAndBoundaryTest(Fixture):
    def test_parallel_activation_is_locked(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        assignment_dir = self.state / ASSIGNMENT
        _mkdir(assignment_dir, 0o700)
        lock_path = assignment_dir / ".lock"
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(activate_solution.ActivationError) as caught:
                self.activate(components="dags")
            self.assertIn("другая активация", str(caught.exception))
        finally:
            os.close(fd)
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])

    def test_unsafe_state_directory_refused(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        os.chmod(self.state, 0o755)
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertIn("0700", str(caught.exception))
        self.assertEqual(self.lab_calls(), [])

    def test_unknown_previous_components_refused(self):
        self.make_release(SHA, self.full_files())
        self.activate(components="dags,dbt,bi")
        state_path = self.state / ASSIGNMENT / "deploy.json"
        doc = json.loads(state_path.read_text(encoding="utf-8"))
        doc.pop("components", None)
        _write(state_path, json.dumps(doc).encode(), 0o600)
        self.make_release(SHA2, {"bi/api/main.py": "print('bi two')\n",
                                 "bi/frontend/index.html": "<div id='root'></div>\n"})
        self.clear_calls()
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(sha=SHA2, components="bi")
        self.assertEqual(caught.exception.step, "precheck")
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(self.docker_calls(), [])

    def test_unsafe_state_file_refused(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.activate(components="dags")
        os.chmod(self.state / ASSIGNMENT / "deploy.json", 0o644)
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertIn("state активации", str(caught.exception))

    def test_bind_directory_symlink_refused(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        link = self.tmp / "dags-link"
        os.symlink(self.dags_dir, link)
        self.base_env = self.base_env.replace(str(self.dags_dir), str(link))
        _write(self.lab_state / "base.env", self.base_env.encode(), 0o600)
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags")
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(self.lab_calls(), [])

    def test_bind_directory_wrong_owner_refused(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        owners = {"dags": (os.geteuid() + 1, os.getegid()),
                  "dbt": (os.geteuid(), os.getegid())}
        with self.assertRaises(activate_solution.ActivationError) as caught:
            activate_solution.activate_release(
                ASSIGNMENT, SHA, str(self.mirror_root), str(self.runtime), str(self.lab_state),
                str(self.state), "dags", owners=owners, lab_sh=str(self.lab_sh),
                docker_binary=str(self.docker))
        self.assertIn("принадлежит не контейнеру", str(caught.exception))
        self.assertEqual(self.lab_calls(), [])

    def test_attempt_diagnostics_failure_and_repeat_have_exact_sha(self):
        self.make_release(SHA, self.full_files())
        self.configure_lab({"bi-deploy": {"exit": 1}})
        with self.assertRaises(activate_solution.ActivationError):
            self.activate()
        import activation_diagnostics
        sources = activation_diagnostics.read_sources(self.lab_state, ASSIGNMENT)
        failed = sources["deploy"]["attempts"][0]
        self.assertEqual(failed["sha"], SHA)
        self.assertEqual(failed["failure_step"], "bi_deploy")
        self.assertEqual(failed["status"], "failed_or_unknown")
        self.assertEqual(failed["steps"][-1]["exit_code"], 1)
        self.configure_lab({})
        self.activate()
        sources = activation_diagnostics.read_sources(self.lab_state, ASSIGNMENT)
        attempts = sources["deploy"]["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual({a["sha"] for a in attempts}, {SHA})
        self.assertEqual(len({a["attempt"] for a in attempts}), 2)
        self.assertEqual({a["status"] for a in attempts}, {"completed", "failed_or_unknown"})

    def test_platform_timeout_kills_process_group_and_marks_failed(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        self.configure_lab({"health": {"spawn": True, "sleep": 30}})
        started = time.monotonic()
        with self.assertRaises(activate_solution.ActivationError) as caught:
            self.activate(components="dags", timeouts={"health": 1})
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(caught.exception.step, "health")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "deploy_failed")
        self.assertEqual(doc["step"], "health")
        self.assertTrue(doc["partial"])
        pid_path = self.runtime / "health.pid"
        self.assertTrue(pid_path.exists())
        pid = int(pid_path.read_text())
        self.assertTrue(_wait_gone(pid), "потомок fake lab.sh остался жив после timeout")

    def test_cancel_marks_state_unknown(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        original = activate_solution._run_lab

        def cancel(lab_sh, lab_state, args, timeout, step):
            if args and args[0] == "health":
                raise KeyboardInterrupt()
            return original(lab_sh, lab_state, args, timeout, step)

        with mock.patch.object(activate_solution, "_run_lab", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                self.activate(components="dags")
        doc = self.state_doc()
        self.assertEqual(doc["status"], "unknown")
        self.assertEqual(doc["attempted_sha"], SHA)
        self.assertIsNone(doc["deployed_sha"])
        self.assertTrue(doc["partial"])

    def test_cli_prints_safe_result_and_refuses_without_paths(self):
        self.make_release(SHA, {"airflow/dags/etl.py": "print(1)\n"})
        args = ["--assignment-id", ASSIGNMENT, "--sha", SHA,
                "--release-root", str(self.mirror_root), "--runtime-dir", str(self.runtime),
                "--lab-state", str(self.lab_state), "--state-dir", str(self.state),
                "--components", "dags"]
        out = io.StringIO()
        with mock.patch.dict(activate_solution.DEFAULT_OWNERS, self.owners), \
                mock.patch.object(activate_solution.shutil, "which", return_value=str(self.docker)):
            with contextlib.redirect_stdout(out):
                self.assertEqual(activate_solution.main(args), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "ready")
        for forbidden in (str(self.mirror_root), str(self.state), str(self.runtime)):
            self.assertNotIn(forbidden, out.getvalue())
        # повреждённый release: код 2 и безопасное сообщение без путей окружения
        self.make_release(SHA2, {"airflow/dags/etl.py": "print(2)\n"})
        os.chmod(self.mirror_root / ASSIGNMENT / SHA2 / "airflow" / "dags" / "etl.py", 0o644)
        err = io.StringIO()
        with mock.patch.dict(activate_solution.DEFAULT_OWNERS, self.owners), \
                mock.patch.object(activate_solution.shutil, "which", return_value=str(self.docker)):
            with contextlib.redirect_stderr(err):
                self.assertEqual(activate_solution.main(args[:3] + [SHA2] + args[4:]), 2)
        self.assertIn("отказ:", err.getvalue())
        for forbidden in (str(self.mirror_root), str(self.state)):
            self.assertNotIn(forbidden, err.getvalue())


def _wait_gone(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


if __name__ == "__main__":
    unittest.main()
