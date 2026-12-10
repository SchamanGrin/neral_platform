"""Локальные тесты автодеплоя `lab_ctl` (`deploy_assignment.py`, #37 блок 2b).

Сквозная связка «Gitea SHA → снимок → доставка → активация на ВМ → страница → commit status»
проверяется настоящими платформенными функциями на временной ФС: настоящий git-репозиторий
(локальный сетевой слой получения), настоящий receiver на stdin и настоящий dispatcher активации.
Подменены только внешние границы: клиент Gitea (сеть), `ssh` (инертный процесс, исполняющий
receiver/dispatcher локально) и `lab.sh` (инертный fake вместо Docker). Реальные Gitea, SSH, Docker,
ClickHouse и ВМ этим не проверяются.
"""

import fcntl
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
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import deploy_assignment  # noqa: E402
import deliver_solution  # noqa: E402
import fetch_solution  # noqa: E402
import gitea_api  # noqa: E402
import receive_solution  # noqa: E402
import solution_snapshot  # noqa: E402

ASSIGNMENT = "larch-01"
GITEA_URL = "https://gitea.example.test"
ENDPOINT = "203.0.113.42"
CANDIDATE_PW = "gitea-candidate-synthetic"
CH_PW = "ch-candidate-synthetic"
TASK_TEXT = "# Задание\n\nБизнес-запрос заказчика.\n"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": tempfile.gettempdir(),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "deploy-test",
    "GIT_AUTHOR_EMAIL": "deploy@example.test",
    "GIT_COMMITTER_NAME": "deploy-test",
    "GIT_COMMITTER_EMAIL": "deploy@example.test",
    "GIT_AUTHOR_DATE": "2024-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2024-01-01T00:00:00+0000",
}

FAKE_LAB = r'''#!/usr/bin/env python3
"""Инертный fake lab.sh: журнал вызовов и заданный код; к Docker не обращается."""
import json
import os
import sys

base = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(base, "lab-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
argv = sys.argv[1:]
with open(os.path.join(base, "lab-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv}) + "\n")
sys.exit(int(config.get(argv[0] if argv else "", {}).get("exit", 0)))
'''

# Тот же `ssh` для обоих удалённых вызовов: доставка исполняет настоящий receiver, активация —
# настоящий dispatcher с тестовыми путями.
FAKE_SSH = r'''#!/usr/bin/env python3
"""Инертный fake ssh: исполняет локальные платформенные модули вместо SSH-вызова."""
import json
import os
import sys

base = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(base, "ssh-argv.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\n")
remote = argv[-1]
if remote.endswith("/receive_solution.py"):
    os.execv(sys.executable, [sys.executable, %(receiver)r, "--release-root", %(release_root)r])
sys.path.insert(0, %(scripts)r)
import lab_dispatch

paths = lab_dispatch.Paths(release_root=%(release_root)r, runtime_dir=%(runtime)r,
                           lab_state=%(lab_state)r, state_dir=%(state_dir)r,
                           page_dir=%(page_dir)r)
raise SystemExit(lab_dispatch.main(["deploy"], paths=paths))
'''


def _mkdir(path, mode):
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
    Path(path).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    os.chmod(path, mode)


def git(root, *args):
    proc = subprocess.run(["git", "-C", str(root)] + list(args), capture_output=True, env=GIT_ENV)
    if proc.returncode != 0:
        raise AssertionError("git %s: %s" % (args[0], proc.stderr.decode("utf-8", "replace")))
    return proc.stdout


class Repo:
    def __init__(self, path):
        self.path = Path(path)
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.path)],
                       capture_output=True, env=GIT_ENV, check=True)

    def write(self, rel, data):
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))

    def commit(self, message="commit"):
        git(self.path, "add", "-A", "--", ".")
        git(self.path, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.path, "rev-parse", "HEAD").decode("ascii").strip()


class FakeGitea:
    """Внешний API Gitea: только сеть подменена; head/set-status вызываются как в production."""

    base_url = GITEA_URL

    def __init__(self, sha):
        self.sha = sha
        self.statuses = []
        self.head_error = None
        # Номер первого вызова set_status, на котором внешний API отвечает отказом (None — никогда).
        self.status_error_from = None

    def head(self, assignment_id):
        if self.head_error:
            raise gitea_api.GiteaError("gitea transport error: GET branches")
        return self.sha

    def set_status(self, assignment_id, sha, state, description):
        if self.status_error_from is not None and len(self.statuses) >= self.status_error_from:
            raise gitea_api.GiteaError("gitea transport error: POST statuses")
        self.statuses.append({"sha": sha, "state": state, "description": description})
        return {"id": len(self.statuses), "state": state}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deploy-assignment-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.chmod(self.tmp, 0o700)
        self.repo = Repo(self.tmp / "repo")
        self.repo.write("bi/api/main.py", "print('bi')\n")
        self.repo.write("bi/frontend/index.html", "<div id='root'></div>\n")
        self.repo.write("README.md", "not delivered\n")
        self.sha1 = self.repo.commit()
        self.lab_root = self.tmp / "lab"
        _mkdir(self.lab_root, 0o700)
        self.snapshots = self.lab_root / "snapshots"
        _mkdir(self.snapshots, 0o700)
        self.submission_snapshots = self.lab_root / "submission-snapshots"
        _mkdir(self.submission_snapshots, 0o700)
        self.diagnostics_archives = self.lab_root / "diagnostics-archives"
        _mkdir(self.diagnostics_archives, 0o700)
        self.release_root = self.tmp / "solutions"
        _mkdir(self.release_root, 0o700)
        self.runtime = self.tmp / "runtime"
        _mkdir(self.runtime, 0o700)
        self.lab_state = self.runtime / "state"
        _mkdir(self.lab_state, 0o700)
        self.page_dir = self.lab_state / "page"
        _mkdir(self.page_dir, 0o700)
        self.deploy_state_dir = self.tmp / "deploy-state"
        _mkdir(self.deploy_state_dir, 0o700)
        _write(self.runtime / "lab.sh", FAKE_LAB, 0o755)
        _write(self.runtime / "compose.yml", "services: {}\n", 0o644)
        _write(self.lab_state / "base.env", "LAB_SOLUTION_DAGS=/nonexistent\n", 0o600)
        _write(self.lab_state / "secret.env",
               "AIRFLOW_USERNAME=candidate\nAIRFLOW_PASSWORD='airflow-synthetic'\n"
               "CLICKHOUSE_CANDIDATE_PASSWORD='%s'\n" % CH_PW, 0o600)
        self.configure_lab({})
        self.bin = self.tmp / "bin"
        _mkdir(self.bin, 0o700)
        # защищённое состояние lab_ctl: A3-кэш, ключ, known_hosts, state Gitea, токен доставки
        self.assignment_state = self.lab_root / "a3.json"
        _write(self.assignment_state, json.dumps({"assignment_id": ASSIGNMENT,
                                                 "vm_id": "epd00000000000000000",
                                                 "public_ip": ENDPOINT, "status": "ready"}), 0o600)
        self.key = self.lab_root / "id_ed25519"
        _write(self.key, "synthetic-key-material\n", 0o600)
        self.known_hosts = self.lab_root / "known_hosts"
        _write(self.known_hosts,
               "%s ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest\n" % ENDPOINT, 0o600)
        self.gitea_state = self.lab_root / (ASSIGNMENT + ".json")
        _write(self.gitea_state, json.dumps({"assignment": ASSIGNMENT, "user": "cand-larch-01",
                                             "password": CANDIDATE_PW, "phase": "ready",
                                             "template": {"README.md": "0" * 64}}), 0o600)
        self.task_file = self.lab_root / "README.md"
        _write(self.task_file, TASK_TEXT, 0o600)
        self.token_file = self.lab_root / "deploy-token"
        _write(self.token_file, "synthetic-deploy-token\n", 0o600)
        self.state_dir = self.lab_root / "deploy"
        _mkdir(self.state_dir, 0o700)
        self.ssh = self.write_fake_ssh()
        self.config = self.write_config()
        self.env = mock.patch.dict(os.environ, {
            "GITEA_URL": GITEA_URL,
            "GITEA_DEPLOY_USER": "deploy-bot",
            "GITEA_DEPLOY_TOKEN_FILE": str(self.token_file),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clone_calls = 0
        original = solution_snapshot.create_snapshot

        def counting(*args, **kwargs):
            self.clone_calls += 1
            return original(*args, **kwargs)

        patcher = mock.patch.object(solution_snapshot, "create_snapshot", counting)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- окружение -------------------------------------------------------
    def configure_lab(self, config):
        _write(self.runtime / "lab-config.json", json.dumps(config), 0o600)

    def write_fake_ssh(self):
        _mkdir(self.bin, 0o700)
        path = self.bin / "ssh"
        _write(path, FAKE_SSH % {
            "receiver": str(Path(receive_solution.__file__)),
            "scripts": str(Path(deploy_assignment.__file__).parent),
            "release_root": str(self.release_root),
            "runtime": str(self.runtime),
            "lab_state": str(self.lab_state),
            "state_dir": str(self.deploy_state_dir),
            "page_dir": str(self.page_dir),
        }, 0o700)
        return path

    def write_config(self, **overrides):
        document = {
            "assignment_id": ASSIGNMENT,
            "components": ["bi"],
            "snapshot_parent": str(self.snapshots),
            "submission_snapshot_parent": str(self.submission_snapshots),
            "diagnostics_archive_parent": str(self.diagnostics_archives),
            "diagnostics_credentials": str(self.lab_root / "diagnostics-credentials.json"),
            "assignment_state": str(self.assignment_state),
            "ssh_key": str(self.key),
            "known_hosts": str(self.known_hosts),
            "gitea_state": str(self.gitea_state),
            "task_file": str(self.task_file),
            "state_dir": str(self.state_dir),
        }
        document.update(overrides)
        path = self.lab_root / "deploy-config.json"
        _write(path, json.dumps(document), 0o600)
        return path

    def transport(self):
        return fetch_solution.Transport("file://" + str(self.repo.path), "file")

    def deploy(self, sha, client):
        return deploy_assignment.deploy_exact(deploy_assignment.load_config(str(self.config)),
                                              sha, client=client, transport=self.transport(),
                                              ssh_binary=str(self.ssh))

    def poll(self, client):
        return deploy_assignment.poll_once(deploy_assignment.load_config(str(self.config)),
                                          client=client, transport=self.transport(),
                                          ssh_binary=str(self.ssh))

    def ssh_calls(self):
        path = self.bin / "ssh-argv.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def lab_calls(self):
        path = self.runtime / "lab-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line)["argv"] for line in path.read_text(encoding="utf-8").splitlines()]

    def clear_logs(self):
        self.clone_calls = 0
        for path in (self.bin / "ssh-argv.jsonl", self.runtime / "lab-calls.jsonl"):
            if path.exists():
                path.unlink()

    def last_deployed(self):
        path = self.state_dir / ASSIGNMENT / deploy_assignment.LAST_DEPLOY_NAME
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def deploy_state(self):
        return json.loads((self.deploy_state_dir / ASSIGNMENT / "deploy.json").read_text(
            encoding="utf-8"))

    def page(self):
        return (self.page_dir / "index.html").read_text(encoding="utf-8")


class DeployExactTest(Fixture):
    def test_one_command_runs_fetch_delivery_activation_and_page(self):
        client = FakeGitea(self.sha1)
        with mock.patch.object(deliver_solution, "deliver_snapshot",
                               side_effect=AssertionError("второй снимок/клон не нужен")):
            result = self.deploy(self.sha1, client)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["deployed_sha"], self.sha1)
        self.assertEqual(result["delivery"], "delivered")
        self.assertEqual(result["files"], 2)
        # доставлен именно проверенный снимок fetch_solution, без второго clone
        self.assertEqual(self.clone_calls, 1)
        release = self.release_root / ASSIGNMENT / self.sha1
        self.assertEqual((release / "bi/api/main.py").read_text(), "print('bi')\n")
        self.assertFalse((release / "README.md").exists())
        # активация на ВМ штатным lab.sh:bi-deploy
        self.assertIn(["bi-deploy", str(release / "bi")], self.lab_calls())
        self.assertEqual(self.deploy_state()["deployed_sha"], self.sha1)
        # страница собрана из state активации и реквизитов кандидата (без платформенных секретов)
        page = self.page()
        for value in (CANDIDATE_PW, self.sha1, "Бизнес-запрос заказчика."):
            self.assertIn(value, page)
        self.assertNotIn("synthetic-deploy-token", page)
        self.assertEqual(self.last_deployed()["deployed_sha"], self.sha1)
        # оба удалённых вызова — фиксированные команды платформы; данные задания в argv не идут
        commands = [argv[-1] for argv in self.ssh_calls()]
        self.assertEqual(commands, [deliver_solution.REMOTE_COMMAND,
                                    deliver_solution.REMOTE_DEPLOY_COMMAND])
        for argv in self.ssh_calls():
            self.assertNotIn(ASSIGNMENT, argv)
            self.assertNotIn(self.sha1, argv)

    def test_repeat_of_same_sha_reuses_release_and_is_not_a_new_clone_in_delivery(self):
        first = self.deploy(self.sha1, FakeGitea(self.sha1))
        self.assertEqual(first["delivery"], "delivered")
        self.clear_logs()
        second = self.deploy(self.sha1, FakeGitea(self.sha1))
        self.assertEqual(second["delivery"], "reused")
        self.assertIn(["bi-deploy", str(self.release_root / ASSIGNMENT / self.sha1 / "bi")],
                      self.lab_calls())

    def test_failed_activation_is_reported_and_not_recorded_as_deployed(self):
        self.configure_lab({"bi-deploy": {"exit": 3}})
        with self.assertRaises(deploy_assignment.DeployError) as caught:
            self.deploy(self.sha1, FakeGitea(self.sha1))
        self.assertEqual(caught.exception.step, "bi_deploy", "шаг берётся из state активации ВМ")
        self.assertIsNone(self.last_deployed(), "неудачная попытка не должна стать успешной")
        self.assertEqual(self.deploy_state()["status"], "deploy_failed")
        self.assertIn(self.sha1, self.page())

    def test_config_is_allowlisted_and_private(self):
        path = self.write_config(extra="x")
        with self.assertRaises(deploy_assignment.DeployError) as caught:
            deploy_assignment.load_config(str(path))
        self.assertEqual(caught.exception.step, "config")
        os.chmod(path, 0o644)
        with self.assertRaises(deploy_assignment.DeployError):
            deploy_assignment.load_config(str(path))
        good = deploy_assignment.load_config(str(self.write_config()))
        self.assertEqual(good.assignment_id, ASSIGNMENT)
        self.assertEqual(good.components, ["bi"])


class PollOnceTest(Fixture):
    def test_new_commit_pending_then_success_and_page_updated(self):
        client = FakeGitea(self.sha1)
        result = self.poll(client)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual([(item["sha"], item["state"]) for item in client.statuses],
                         [(self.sha1, "pending"), (self.sha1, "success")])
        self.assertEqual(self.last_deployed()["deployed_sha"], self.sha1)
        self.assertIn(self.sha1, self.page())

    def test_same_sha_is_not_redeployed(self):
        client = FakeGitea(self.sha1)
        self.poll(client)
        self.clear_logs()
        client.statuses = []
        result = self.poll(FakeGitea(self.sha1))
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.lab_calls(), [])
        self.assertEqual(client.statuses, [], "повтор без нового commit не меняет статус")

    def test_new_change_after_successful_deploy_is_deployed(self):
        self.poll(FakeGitea(self.sha1))
        self.repo.write("bi/api/main.py", "print('bi v2')\n")
        self.sha2 = self.repo.commit("v2")
        client = FakeGitea(self.sha2)
        result = self.poll(client)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(self.last_deployed()["deployed_sha"], self.sha2)
        release = self.release_root / ASSIGNMENT / self.sha2
        self.assertEqual((release / "bi/api/main.py").read_text(), "print('bi v2')\n")
        self.assertIn(self.sha2, self.page())

    def test_failure_sets_failure_status_and_keeps_last_successful_sha(self):
        self.poll(FakeGitea(self.sha1))
        self.repo.write("bi/api/main.py", "print('bi v2')\n")
        self.sha2 = self.repo.commit("v2")
        self.configure_lab({"bi-deploy": {"exit": 3}})
        client = FakeGitea(self.sha2)
        with self.assertRaises(deploy_assignment.DeployError):
            self.poll(client)
        self.assertEqual([(item["sha"], item["state"]) for item in client.statuses],
                         [(self.sha2, "pending"), (self.sha2, "failure")])
        self.assertIn("bi_deploy", client.statuses[-1]["description"])
        self.assertEqual(self.last_deployed()["deployed_sha"], self.sha1,
                         "последний успешный SHA стёрт отказом")

    def test_gitea_failure_is_not_reported_as_success(self):
        client = FakeGitea(self.sha1)
        client.head_error = True
        with self.assertRaises(deploy_assignment.DeployError) as caught:
            self.poll(client)
        self.assertEqual(caught.exception.step, "gitea_head")
        self.assertEqual(self.ssh_calls(), [])
        self.assertIsNone(self.last_deployed())

    def test_status_write_failure_after_deploy_is_reported(self):
        client = FakeGitea(self.sha1)
        client.status_error_from = 1
        with self.assertRaises(deploy_assignment.DeployError) as caught:
            self.poll(client)
        self.assertEqual(caught.exception.step, "gitea_status")
        self.assertEqual(self.last_deployed()["deployed_sha"], self.sha1,
                         "развёрнутый SHA не должен теряться из-за отказа Gitea")

    def test_parallel_cycle_gets_busy_instead_of_double_deploy(self):
        directory = self.state_dir / ASSIGNMENT
        _mkdir(directory, 0o700)
        lock_path = directory / deploy_assignment.LOCK_NAME
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        client = FakeGitea(self.sha1)
        result = self.poll(client)
        self.assertEqual(result["status"], "busy")
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(client.statuses, [])

    def test_cli_reports_safe_result(self):
        client = FakeGitea(self.sha1)
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + ":" + os.environ["PATH"]}), \
                mock.patch.object(gitea_api.GiteaClient, "from_env", return_value=client):
            with mock.patch.object(fetch_solution, "GiteaSource") as source:
                source.from_env.return_value = fetch_solution.GiteaSource(
                    GITEA_URL, "deploy-bot", str(self.token_file))
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(deploy_assignment.sys, "stdout", stdout), \
                        mock.patch.object(deploy_assignment.sys, "stderr", stderr), \
                        mock.patch.object(fetch_solution, "_https_transport",
                                          return_value=self.transport()):
                    code = deploy_assignment.main(["deploy", "--config", str(self.config),
                                                   "--sha", self.sha1])
        self.assertEqual(code, 0, stderr.getvalue())
        text = stdout.getvalue() + stderr.getvalue()
        self.assertIn(self.sha1, text)
        self.assertNotIn(CANDIDATE_PW, text)
        self.assertNotIn("synthetic-key-material", text)
        self.assertNotIn("synthetic-deploy-token", text)
        self.assertNotIn(ENDPOINT, text)


class SystemdUnitsTest(unittest.TestCase):
    """Таймер и сервис на `lab_ctl` запускают ровно тот один цикл, который проверен выше."""

    def setUp(self):
        self.deploy = Path(__file__).resolve().parents[1] / "deploy"
        self.service = (self.deploy / "neral-lab-poll@.service").read_text(encoding="utf-8")
        self.timer = (self.deploy / "neral-lab-poll@.timer").read_text(encoding="utf-8")

    def test_service_runs_one_poll_cycle_of_the_installed_module(self):
        self.assertIn("Type=oneshot", self.service)
        self.assertIn("User=lab", self.service)
        self.assertIn("EnvironmentFile=/etc/neral-lab/gitea.env", self.service)
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/neral/lab/scripts/deploy_assignment.py "
                      "poll-once --config /var/lib/neral-lab/assignments/%i.json", self.service)
        self.assertIn("TimeoutStartSec=%d" % deliver_solution.DEPLOY_TIMEOUT, self.service)
        self.assertNotIn("sudo", self.service, "таймер не должен запускать sudo/root-shell")

    def test_timer_polls_every_30_seconds_without_queue(self):
        self.assertIn("OnUnitActiveSec=30s", self.timer)
        self.assertIn("OnBootSec=30s", self.timer)
        self.assertIn("Unit=neral-lab-poll@%i.service", self.timer)
        self.assertIn("WantedBy=timers.target", self.timer)


if __name__ == "__main__":
    unittest.main()
