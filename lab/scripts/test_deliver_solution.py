"""Локальные тесты SSH-доставки снимка и доверенного receiver (stdlib unittest, temp-git, fake ssh).

Сеть не используется: SSH подменяется инертным fake-процессом, receiver проверяется настоящим
Python на stdin и временном каталоге. Содержимое решения инертное и не исполняется. Настоящие
SSH, host key, ВМ и `/srv/lab/solutions` этими тестами не проверяются.
"""

import contextlib
import errno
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
import deliver_solution  # noqa: E402
import solution_snapshot  # noqa: E402
import receive_solution  # noqa: E402

ASSIGNMENT = "retail-demo"
ENDPOINT = "203.0.113.77"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": tempfile.gettempdir(),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "deliver-test",
    "GIT_AUTHOR_EMAIL": "deliver@example.test",
    "GIT_COMMITTER_NAME": "deliver-test",
    "GIT_COMMITTER_EMAIL": "deliver@example.test",
    "GIT_AUTHOR_DATE": "2024-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2024-01-01T00:00:00+0000",
}
FAKE_SSH = '''#!/usr/bin/env python3
"""Инертный fake ssh: читает payload, пишет журналы и выбранный ответ; к ssh не обращается."""
import json
import os
import subprocess
import sys
import time

MODE = %(mode)r
ACK_STATUS = %(ack_status)r
ACK_TEXT = %(ack_text)r
EXIT_CODE = %(exit_code)d
ARGV_LOG = %(argv_log)r
ENV_LOG = %(env_log)r
PAYLOAD_LOG = %(payload_log)r
PID_LOG = %(pid_log)r
ACK_LIMIT = %(ack_limit)d

if ARGV_LOG:
    with open(ARGV_LOG, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv[1:]))
if ENV_LOG:
    with open(ENV_LOG, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(os.environ)))
if MODE == "hang":
    time.sleep(30)
data = sys.stdin.buffer.read()
if PAYLOAD_LOG:
    with open(PAYLOAD_LOG, "wb") as handle:
        handle.write(data)
if MODE == "orphan":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open(PID_LOG, "w", encoding="utf-8") as handle:
        handle.write(str(child.pid))
    time.sleep(30)
if MODE == "flood-ack":
    sys.stdout.write("x" * (ACK_LIMIT + 1))
    sys.stdout.flush()
    sys.exit(0)
try:
    header = json.loads(data.split(b"\\n", 1)[0])
except (ValueError, IndexError):
    header = {}
if MODE == "ack":
    ack = {"status": ACK_STATUS, "assignment_id": header.get("assignment_id"),
           "sha": header.get("commit"), "files": header.get("total_files"),
           "bytes": header.get("total_bytes")}
    sys.stdout.write(json.dumps(ack) + "\\n")
elif MODE == "bad-ack":
    sys.stdout.write(ACK_TEXT)
elif MODE == "lost":
    pass
elif MODE == "nonzero":
    sys.stdout.write(json.dumps({"status": "delivered",
                                 "assignment_id": header.get("assignment_id"),
                                 "sha": header.get("commit"),
                                 "files": header.get("total_files"),
                                 "bytes": header.get("total_bytes")}) + "\\n")
sys.stdout.flush()
sys.stderr.write("\\x1b[31mSECRET-STDERR\\x1b[0m\\n")
sys.stdout.flush()
sys.exit(EXIT_CODE)
'''


def git(root, *args, input=None):
    proc = subprocess.run(["git", "-C", str(root)] + list(args), input=input,
                          capture_output=True, env=GIT_ENV)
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


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deliver-test-"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.parent = self.tmp / "snapshots"
        self.parent.mkdir(mode=0o700)
        self.repo = Repo(self.tmp / "mirror")
        self.repo.write("airflow/dags/dag.py", "print('inert')\n")
        self.repo.write("dbt/models/m.sql", "select 1\n")
        self.repo.write("bi/api/main.py", "app = None\n")
        self.repo.write("docker-compose.yml", "services: {}\n")
        self.repo.write("Dockerfile", "FROM scratch\n")
        self.sha = self.repo.commit()
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir(mode=0o700)
        self.state_path = self.tmp / "state.json"
        self.key_path = self.tmp / "id_ed25519"
        self.known_hosts = self.tmp / "known_hosts"
        self.write_state()
        self.key_path.write_text("synthetic-key-material\n")
        os.chmod(self.key_path, 0o600)
        self.write_known_hosts()

    def write_state(self, **overrides):
        doc = {"assignment_id": ASSIGNMENT, "vm_id": "epd00000000000000000",
               "public_ip": ENDPOINT, "status": "ready"}
        doc.update(overrides)
        self.state_path.write_text(json.dumps(doc))
        os.chmod(self.state_path, 0o600)

    def write_known_hosts(self, endpoint=ENDPOINT):
        self.known_hosts.write_text("%s ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest\n" % endpoint)
        os.chmod(self.known_hosts, 0o600)

    def fake_ssh(self, mode="ack", ack_status="delivered", ack_text="", exit_code=0):
        script = self.bindir / "ssh"
        script.write_text(FAKE_SSH % {
            "mode": mode, "ack_status": ack_status, "ack_text": ack_text,
            "exit_code": exit_code, "argv_log": str(self.tmp / "argv.json"),
            "env_log": str(self.tmp / "env.json"),
            "payload_log": str(self.tmp / "payload.bin"),
            "pid_log": str(self.tmp / "child.pid"),
            "ack_limit": deliver_solution.MAX_ACK_BYTES,
        })
        script.chmod(0o700)
        return str(script)

    def fake_receiver_ssh(self, release_root):
        """Fake ssh, который сразу исполняет доверенный receiver: локальная сквозная связка."""
        script = self.bindir / "ssh-receiver"
        script.write_text("#!/usr/bin/env python3\nimport os, sys\n"
                          "os.execv(sys.executable, [sys.executable, %r, '--release-root', %r])\n"
                          % (str(Path(receive_solution.__file__)), str(release_root)))
        script.chmod(0o700)
        return str(script)

    def deliver(self, ssh_binary=None, timeout=5, **kwargs):
        return deliver_solution.deliver_snapshot(
            str(self.repo.path), ASSIGNMENT, self.sha, str(self.parent),
            str(self.state_path), str(self.key_path), str(self.known_hosts),
            ssh_binary=ssh_binary or self.fake_ssh(), timeout=timeout, **kwargs)

    def snapshot_entries(self):
        result = solution_snapshot.create_snapshot(str(self.repo.path), ASSIGNMENT, self.sha,
                                                   str(self.parent))
        return result, {item["path"]: item for item in result["manifest"]["files"]}


class DeliveryTests(Fixture):
    def test_delivers_verified_snapshot_with_fixed_ssh_policy(self):
        self.repo.write("README.md", "not delivered\n")
        self.sha = self.repo.commit("readme")
        os.environ["GITEA_DEPLOY_TOKEN"] = "synthetic-token-in-env"
        os.environ["SSH_AUTH_SOCK"] = "/tmp/synthetic-agent.sock"
        self.addCleanup(os.environ.pop, "GITEA_DEPLOY_TOKEN", None)
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)

        result = self.deliver()

        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["commit"], self.sha)
        self.assertEqual(result["files"], 3)
        payload = (self.tmp / "payload.bin").read_bytes()
        header_raw, rest = payload.split(b"\n", 1)
        header = json.loads(header_raw)
        self.assertEqual(header["assignment_id"], ASSIGNMENT)
        self.assertEqual(header["commit"], self.sha)
        self.assertEqual(header["total_files"], 3)
        self.assertEqual(sorted(item["path"] for item in header["files"]),
                         ["airflow/dags/dag.py", "bi/api/main.py", "dbt/models/m.sql"])
        expected = b"".join((self.repo.path / item["path"]).read_bytes() for item in header["files"])
        self.assertEqual(rest, expected)
        self.assertNotIn(b"docker-compose.yml", payload)
        self.assertNotIn(b"README.md", payload)

        argv = json.loads((self.tmp / "argv.json").read_text())
        joined = "\n".join(argv)
        for option in ("-F\n/dev/null", "BatchMode=yes", "IdentitiesOnly=yes", "ForwardAgent=no",
                       "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                       "GlobalKnownHostsFile=/dev/null",
                       "UserKnownHostsFile=" + str(self.known_hosts), "LogLevel=ERROR"):
            self.assertIn(option, joined)
        self.assertIn(str(self.key_path), argv)
        self.assertIn("ubuntu", argv)
        self.assertIn(ENDPOINT, argv)
        self.assertIn(deliver_solution.REMOTE_COMMAND, argv)
        self.assertNotIn(ASSIGNMENT, argv)
        self.assertNotIn(self.sha, argv)
        self.assertNotIn("StrictHostKeyChecking=no", joined)
        self.assertNotIn("accept-new", joined)
        self.assertNotIn("-A", argv)
        env = json.loads((self.tmp / "env.json").read_text())
        self.assertNotIn("GITEA_DEPLOY_TOKEN", env)
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertNotIn("synthetic-key-material", json.dumps(result))

    def test_remote_command_is_exact_sudo_receiver_without_release_root(self):
        # receiver пишет release root 0700 root: запуск через sudo -n с точными аргументами;
        # drop-in install_runtime.py не даёт wildcard/SETENV/--release-root.
        self.assertEqual(deliver_solution.REMOTE_COMMAND,
                         "/usr/bin/sudo -n /usr/bin/python3 -I "
                         "/usr/local/lib/neral/receive_solution.py")
        self.assertNotIn("--release-root", deliver_solution.REMOTE_COMMAND)
        self.assertNotRegex(deliver_solution.REMOTE_COMMAND, r"[*?\[\]{}()'\"]")
        argv = deliver_solution.build_ssh_command(
            "ssh", ENDPOINT, "ubuntu", str(self.key_path), str(self.known_hosts))
        self.assertEqual(argv[-1], deliver_solution.REMOTE_COMMAND)

    def test_reused_ack_is_accepted(self):
        result = self.deliver(ssh_binary=self.fake_ssh(ack_status="reused"))
        self.assertEqual(result["status"], "reused")

    def test_snapshot_header_over_old_limit_is_delivered(self):
        for index in range(610):
            self.repo.write("dbt/models/extra_%03d.sql" % index,
                            ("select %d\n" % index).encode("utf-8"))
        self.sha = self.repo.commit("many files")
        snapshot, _ = self.snapshot_entries()
        entries = sorted((item["path"], item["size"], item["sha256"])
                         for item in snapshot["manifest"]["files"])
        total = sum(item["size"] for item in snapshot["manifest"]["files"])
        header = deliver_solution._payload_header(ASSIGNMENT, self.sha, entries, total)
        self.assertGreater(len(header), 64 * 1024, "регрессия не воспроизведена")
        self.assertLessEqual(len(header), deliver_solution.MAX_WIRE_HEADER_BYTES)
        release_root = self.tmp / "solutions"
        release_root.mkdir(mode=0o700)
        result = self.deliver(ssh_binary=self.fake_receiver_ssh(release_root))
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["files"], 613)
        release = release_root / ASSIGNMENT / self.sha
        self.assertEqual((release / "dbt/models/extra_609.sql").read_text(), "select 609\n")

    def test_oversized_wire_header_is_refused_before_ssh(self):
        header = b"x" * (deliver_solution.MAX_WIRE_HEADER_BYTES + 1)
        with mock.patch.object(deliver_solution, "_payload_header", return_value=header):
            with self.assertRaises(deliver_solution.DeliveryError) as caught:
                self.deliver()
        self.assertIn("заголовок payload больше предела", str(caught.exception))
        self.assertFalse((self.tmp / "argv.json").exists(), "ssh запущен с чрезмерным заголовком")

    def test_payload_is_accepted_by_real_receiver_end_to_end(self):
        release_root = self.tmp / "solutions"
        release_root.mkdir(mode=0o700)
        fake = self.fake_receiver_ssh(release_root)
        first = self.deliver(ssh_binary=fake)
        self.assertEqual(first["status"], "delivered")
        release = release_root / ASSIGNMENT / self.sha
        self.assertEqual((release / "dbt/models/m.sql").read_text(), "select 1\n")
        self.assertFalse((release / "docker-compose.yml").exists())
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        second = self.deliver(ssh_binary=fake)
        self.assertEqual(second["status"], "reused")

    def test_cli_reports_safe_result_without_writing_state(self):
        fake = self.fake_ssh()
        before = self.state_path.read_bytes()
        env = dict(os.environ)
        env["PATH"] = str(self.bindir) + ":" + os.environ.get("PATH", "/usr/bin:/bin")
        script = Path(deliver_solution.__file__)
        proc = subprocess.run([
            sys.executable, str(script), "--repo", str(self.repo.path),
            "--assignment-id", ASSIGNMENT, "--sha", self.sha,
            "--snapshot-parent", str(self.parent), "--assignment-state", str(self.state_path),
            "--ssh-key", str(self.key_path), "--known-hosts", str(self.known_hosts),
        ], capture_output=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["commit"], self.sha)
        self.assertNotIn("deployed_sha", proc.stdout.decode())
        text = proc.stdout.decode() + proc.stderr.decode()
        for hidden in (ENDPOINT, str(self.state_path), str(self.key_path), "synthetic-key-material",
                       "SECRET-STDERR", "\x1b["):
            self.assertNotIn(hidden, text)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertTrue(Path(fake).exists())

    def test_state_without_status_is_accepted(self):
        self.state_path.write_text(json.dumps({"vm_id": "epd00000000000000000",
                                               "public_ip": ENDPOINT}))
        os.chmod(self.state_path, 0o600)
        self.assertEqual(self.deliver()["status"], "delivered")

    def test_rejects_host_key_without_pin_before_ssh(self):
        self.write_known_hosts(endpoint="198.51.100.9")
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver()
        self.assertIn("не закреплён", str(caught.exception))
        self.assertFalse((self.tmp / "argv.json").exists(), "ssh запущен без pin")

    def test_rejects_unsafe_state_and_key_files(self):
        cases = [
            ("hostname", lambda: self.write_state(public_ip="gitea.example.test")),
            ("ssh-option", lambda: self.write_state(public_ip="-oProxyCommand=evil")),
            ("not-ready", lambda: self.write_state(status="stopped")),
            ("other-assignment", lambda: self.write_state(assignment_id="other")),
            ("no-vm", lambda: self.write_state(vm_id="")),
        ]
        for name, change in cases:
            with self.subTest(name=name):
                change()
                with self.assertRaises(deliver_solution.DeliveryError):
                    self.deliver()
                self.write_state()
        for mode in (0o644, 0o400):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.state_path, mode)
                with self.assertRaises(deliver_solution.DeliveryError):
                    self.deliver()
                os.chmod(self.state_path, 0o600)
        os.chmod(self.key_path, 0o644)
        with self.assertRaises(deliver_solution.DeliveryError):
            self.deliver()
        os.chmod(self.key_path, 0o600)
        os.unlink(self.known_hosts)
        os.symlink(self.tmp / "other", self.known_hosts)
        with self.assertRaises(deliver_solution.DeliveryError):
            self.deliver()

    def test_timeout_kills_own_process_group(self):
        fake = self.fake_ssh(mode="orphan")
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver(ssh_binary=fake, timeout=0.8)
        self.assertIn("не завершил", str(caught.exception))
        self.assertIn("состояние неизвестно", str(caught.exception))
        child = int((self.tmp / "child.pid").read_text())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("потомок fake ssh остался жив после timeout")

    def test_nonzero_exit_and_lost_or_bad_ack_are_unknown(self):
        cases = [("nonzero", 7), ("lost", 0), ("bad-ack", 0)]
        for mode, code in cases:
            with self.subTest(mode=mode):
                fake = self.fake_ssh(mode=mode, ack_text='{"status": "delivered"', exit_code=code)
                with self.assertRaises(deliver_solution.DeliveryError) as caught:
                    self.deliver(ssh_binary=fake)
                self.assertIn("состояние неизвестно", str(caught.exception))
                self.assertNotIn("SECRET-STDERR", str(caught.exception))

    def test_ssh_255_is_honest_unknown_state(self):
        fake = self.fake_ssh(mode="lost", exit_code=255)
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver(ssh_binary=fake)
        text = str(caught.exception)
        self.assertIn("код 255", text)
        self.assertIn("состояние неизвестно", text)
        self.assertIn("повтор безопасен", text)
        self.assertNotIn("SECRET-STDERR", text)

    def test_ack_must_match_assignment_sha_and_counts(self):
        wrong = json.dumps({"status": "delivered", "assignment_id": ASSIGNMENT,
                            "sha": "0" * 40, "files": 3, "bytes": 100})
        fake = self.fake_ssh(mode="bad-ack", ack_text=wrong)
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver(ssh_binary=fake)
        self.assertIn("другому заданию/SHA", str(caught.exception))

    def test_oversized_ack_is_refused(self):
        fake = self.fake_ssh(mode="flood-ack")
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver(ssh_binary=fake)
        self.assertIn("ответ удалённого процесса больше предела", str(caught.exception))

    def test_tampered_snapshot_is_not_delivered(self):
        result, _ = self.snapshot_entries()
        snapshot = Path(result["destination"])
        target = snapshot / "dbt/models/m.sql"
        target.write_text("select 999\n")
        manifest_path = snapshot / "manifest.json"
        doc = json.loads(manifest_path.read_text())
        for item in doc["files"]:
            if item["path"] == "dbt/models/m.sql":
                data = target.read_bytes()
                item["size"] = len(data)
                item["sha256"] = hashlib.sha256(data).hexdigest()
        doc["total_bytes"] = sum(item["size"] for item in doc["files"])
        manifest_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        fake = self.fake_ssh()
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            self.deliver(ssh_binary=fake)
        self.assertIn("не совпадает с объектами commit", str(caught.exception))
        self.assertFalse((self.tmp / "argv.json").exists(), "ssh запущен с подменённым снимком")

    def test_verified_snapshot_rejects_extra_file(self):
        result, _ = self.snapshot_entries()
        extra = Path(result["destination"]) / "dbt/extra.sql"
        extra.write_text("select 2\n")
        os.chmod(extra, 0o600)
        with self.assertRaises(deliver_solution.DeliveryError) as caught:
            deliver_solution._verified_snapshot(result, ASSIGNMENT, self.sha)
        self.assertIn("повреждён или подменён", str(caught.exception))


def build_payload(assignment=ASSIGNMENT, sha=None, files=None, totals=None):
    sha = sha or "a" * 40
    files = files if files is not None else {"dbt/models/m.sql": b"select 1\n"}
    entries = []
    for path in sorted(files):
        data = files[path]
        entries.append({"path": path, "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest()})
    header = {"assignment_id": assignment, "commit": sha, "files": entries,
              "total_bytes": sum(item["size"] for item in entries), "total_files": len(entries)}
    if totals:
        header.update(totals)
    raw = json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return raw + b"\n" + b"".join(files[path] for path in sorted(files))


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="receive-test-"))
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "solutions"
        self.root.mkdir(mode=0o700)
        self.sha = "b" * 40
        self.script = Path(receive_solution.__file__)

    def run_receiver(self, payload, root=None, timeout=20):
        return subprocess.run([sys.executable, str(self.script), "--release-root",
                               str(root or self.root)], input=payload, capture_output=True,
                              timeout=timeout)

    def start_receiver(self, deadline):
        """Настоящий receiver CLI с внутренним малым deadline и удерживаемым stdin."""
        code = ("import sys; sys.path.insert(0, %r); import receive_solution; "
                "sys.exit(receive_solution.main(['--release-root', %r], timeout=%r))"
                % (str(Path(receive_solution.__file__).parent), str(self.root), deadline))
        return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def wait_held_stdin(self, proc, timeout=10):
        try:
            proc.wait(timeout=timeout)
        finally:
            out, err = proc.communicate(timeout=5)
        return out, err

    def release(self, assignment=ASSIGNMENT, sha=None):
        return self.root / assignment / (sha or self.sha)

    def test_publishes_release_with_private_modes_and_manifest(self):
        payload = build_payload(sha=self.sha)
        proc = self.run_receiver(payload)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        ack = json.loads(proc.stdout)
        self.assertEqual(ack, {"status": "delivered", "assignment_id": ASSIGNMENT,
                               "sha": self.sha, "files": 1, "bytes": len("select 1\n")})
        release = self.release()
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        self.assertEqual((release / "dbt/models/m.sql").read_text(), "select 1\n")
        self.assertEqual(stat.S_IMODE((release / "dbt/models/m.sql").stat().st_mode), 0o600)
        manifest = json.loads((release / "manifest.json").read_text())
        self.assertEqual(manifest["commit"], self.sha)
        self.assertEqual(manifest["total_files"], 1)
        self.assertEqual(sorted(p.name for p in (release.parent).iterdir()),
                         [self.sha], "staging не оставлен")

    def test_repeat_is_reused_and_tampering_is_not_overwritten(self):
        payload = build_payload(sha=self.sha)
        first = self.run_receiver(payload)
        self.assertEqual(json.loads(first.stdout)["status"], "delivered")
        second = self.run_receiver(payload)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(json.loads(second.stdout)["status"], "reused")
        tampered = self.release() / "dbt/models/m.sql"
        tampered.write_text("select 999\n")
        before = tampered.read_bytes()
        third = self.run_receiver(payload)
        self.assertEqual(third.returncode, 2)
        self.assertIn("повреждён или подменён", third.stderr.decode("utf-8", "replace"))
        self.assertEqual(tampered.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.release().parent.iterdir()), [self.sha])

    def test_symlink_inside_existing_release_is_refused(self):
        self.run_receiver(build_payload(sha=self.sha))
        release = self.release()
        target = release / "dbt/models/link.sql"
        os.symlink("m.sql", target)
        proc = self.run_receiver(build_payload(sha=self.sha))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("symlink", proc.stderr.decode("utf-8", "replace"))
        self.assertTrue(target.is_symlink())

    def test_sigterm_removes_own_staging(self):
        import signal
        header = json.loads(build_payload(sha=self.sha).split(b"\n", 1)[0])
        header["files"][0]["size"] = 1024 * 1024
        header["total_bytes"] = 1024 * 1024
        payload = json.dumps(header).encode() + b"\n" + b"partial"
        proc = subprocess.Popen([sys.executable, str(self.script), "--release-root", str(self.root)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        proc.stdin.write(payload)
        proc.stdin.flush()
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual(out.strip(), b"")
        assignment_dir = self.root / ASSIGNMENT
        self.assertEqual(sorted(assignment_dir.iterdir()), [])
        self.assertFalse(self.release().exists())

    def test_foreign_empty_destination_is_not_replaced(self):
        destination = self.release()
        destination.mkdir(parents=True, mode=0o700)
        proc = self.run_receiver(build_payload(sha=self.sha))
        self.assertEqual(proc.returncode, 2)
        self.assertTrue(destination.is_dir())
        self.assertEqual(list(destination.iterdir()), [])
        self.assertFalse(any(p.name.startswith(".staging-")
                             for p in destination.parent.iterdir()))

    def test_unsafe_payloads_are_refused_before_publication(self):
        good = {"dbt/models/m.sql": b"select 1\n"}
        cases = {
            "traversal": build_payload(files={"dbt/../evil.sql": b"x"}),
            "absolute": build_payload(files={"/etc/passwd": b"x"}),
            "dotgit": build_payload(files={"dbt/.git/config": b"x"}),
            "outside": build_payload(files={"README.md": b"x"}),
            "control": build_payload(files={"dbt/bad\nname.sql": b"x"}),
            "bad-sha": build_payload(sha="A" * 40),
            "bad-assignment": build_payload(assignment="../evil"),
            "wrong-total": build_payload(files=good, totals={"total_bytes": 999}),
        }
        duplicate = json.loads(build_payload(files=good).split(b"\n", 1)[0])
        duplicate["files"].append(dict(duplicate["files"][0]))
        duplicate["total_files"] = 2
        duplicate["total_bytes"] *= 2
        cases["duplicate"] = json.dumps(duplicate).encode() + b"\n" + good["dbt/models/m.sql"] * 2
        for name, payload in cases.items():
            with self.subTest(name=name):
                proc = self.run_receiver(payload)
                self.assertEqual(proc.returncode, 2, name)
                self.assertFalse(self.release().exists(), "%s: release создан при отказе" % name)

    def test_wrong_hash_truncated_and_extra_bytes_are_refused(self):
        header = json.loads(build_payload(sha=self.sha).split(b"\n", 1)[0])
        header["files"][0]["sha256"] = "0" * 64
        wrong = json.dumps(header).encode() + b"\n" + b"select 1\n"
        truncated = build_payload(sha=self.sha)[:-3]
        extra = build_payload(sha=self.sha) + b"x"
        for name, payload in (("wrong-hash", wrong), ("truncated", truncated),
                              ("extra", extra)):
            with self.subTest(name=name):
                proc = self.run_receiver(payload)
                self.assertEqual(proc.returncode, 2, name)
                self.assertFalse(self.release().exists())

    def test_payload_is_written_but_never_executed(self):
        marker = self.tmp / "executed"
        payload = build_payload(sha=self.sha, files={
            "bi/api/main.py": ("open(%r, 'w').write('x')\n" % str(marker)).encode(),
        })
        proc = self.run_receiver(payload)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertFalse(marker.exists(), "payload исполнен receiver-ом")

    def test_file_count_limit_and_modes_via_internal_api(self):
        files = {"dbt/models/%d.sql" % index: b"x" for index in range(3)}
        payload = build_payload(sha=self.sha, files=files)
        restricted = receive_solution.Limits(max_files=2)
        with self.assertRaises(receive_solution.ReceiveError):
            receive_solution.receive_stream(__import__("io").BytesIO(payload), str(self.root),
                                            limits=restricted)
        self.assertFalse(self.release().exists())
        proc = self.run_receiver(build_payload(sha=self.sha, files=files))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        release = self.release()
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        for path in ("dbt", "dbt/models", "dbt/models/0.sql"):
            self.assertEqual(stat.S_IMODE((release / path).stat().st_mode),
                             0o700 if (release / path).is_dir() else 0o600)

    def test_empty_snapshot_is_valid_and_insecure_root_is_refused(self):
        proc = self.run_receiver(build_payload(sha=self.sha, files={}))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(proc.stdout)["files"], 0)
        self.assertTrue((self.release() / "manifest.json").is_file())
        os.chmod(self.root, 0o755)
        proc = self.run_receiver(build_payload(sha="c" * 40))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("корень release небезопасен", proc.stderr.decode("utf-8", "replace"))

    def test_header_limit_matches_two_thousand_file_snapshot(self):
        files = {"dbt/models/m%04d.sql" % index: b"x" for index in range(2000)}
        payload = build_payload(sha=self.sha, files=files)
        header_length = len(payload.split(b"\n", 1)[0])
        self.assertGreater(header_length, 64 * 1024, "старый предел не превышен")
        self.assertLessEqual(header_length, receive_solution.MAX_HEADER_BYTES)
        proc = self.run_receiver(payload)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        ack = json.loads(proc.stdout)
        self.assertEqual(ack["status"], "delivered")
        self.assertEqual(ack["files"], 2000)
        self.assertTrue((self.release() / "dbt/models/m1999.sql").is_file())
        too_many = {"dbt/models/m%04d.sql" % index: b"x" for index in range(2001)}
        proc = self.run_receiver(build_payload(sha="d" * 40, files=too_many))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("файлов в payload больше предела", proc.stderr.decode("utf-8", "replace"))
        self.assertFalse(self.release(sha="d" * 40).exists())

    def test_deadline_interrupts_header_stall(self):
        proc = self.start_receiver(0.5)
        proc.stdin.write(b'{"assignment_id":"retail-demo","commit":')
        proc.stdin.flush()
        out, err = self.wait_held_stdin(proc)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(out.strip(), b"")
        self.assertIn("приём не завершился за", err.decode("utf-8", "replace"))
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_deadline_interrupts_body_stall_and_removes_staging(self):
        header = json.loads(build_payload(sha=self.sha).split(b"\n", 1)[0])
        header["files"][0]["size"] = 1024 * 1024
        header["total_bytes"] = 1024 * 1024
        proc = self.start_receiver(0.5)
        proc.stdin.write(json.dumps(header).encode() + b"\n" + b"partial")
        proc.stdin.flush()
        out, err = self.wait_held_stdin(proc)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(out.strip(), b"")
        self.assertIn("приём не завершился за", err.decode("utf-8", "replace"))
        self.assertFalse(self.release().exists())
        assignment_dir = self.root / ASSIGNMENT
        self.assertEqual(list(assignment_dir.iterdir()), [])

    def test_deadline_interrupts_eof_stall_and_removes_staging(self):
        proc = self.start_receiver(0.5)
        proc.stdin.write(build_payload(sha=self.sha))
        proc.stdin.flush()
        out, err = self.wait_held_stdin(proc)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(out.strip(), b"")
        self.assertIn("приём не завершился за", err.decode("utf-8", "replace"))
        self.assertFalse(self.release().exists())
        self.assertEqual(list((self.root / ASSIGNMENT).iterdir()), [])

    def test_error_with_failed_cleanup_keeps_both_messages(self):
        header = json.loads(build_payload(sha=self.sha).split(b"\n", 1)[0])
        header["files"][0]["sha256"] = "0" * 64
        payload = json.dumps(header).encode() + b"\n" + b"select 1\n"
        with mock.patch.object(receive_solution, "_remove_staging",
                               return_value="не удалось удалить собственный staging .staging-dead"):
            with self.assertRaises(receive_solution.ReceiveError) as caught:
                receive_solution.receive_stream(io.BytesIO(payload), str(self.root))
        text = str(caught.exception)
        self.assertIn("sha256 файла не совпал", text)
        self.assertIn(".staging-dead", text)
        self.assertNotIn(str(self.root), text)
        self.assertFalse(self.release().exists())

    def test_cancel_with_failed_cleanup_preserves_cancel_and_reports(self):
        header = build_payload(sha=self.sha).split(b"\n", 1)[0] + b"\n"
        stderr = io.StringIO()
        with mock.patch.object(receive_solution, "_remove_staging",
                               return_value="не удалось удалить собственный staging .staging-cancel"), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(KeyboardInterrupt):
                receive_solution.receive_stream(_CancelAfterHeader(header), str(self.root))
        self.assertIn("предупреждение", stderr.getvalue())
        self.assertIn(".staging-cancel", stderr.getvalue())
        self.assertFalse(self.release().exists())

    def test_reused_race_with_failed_cleanup_is_not_acknowledged(self):
        payload = build_payload(sha=self.sha)
        release = self.release()
        real_lexists = os.path.lexists
        skipped = []

        def lexists(path):
            if os.fspath(path) == str(release) and not skipped:
                skipped.append(path)
                return False
            return real_lexists(path)

        def racy_publish(staging, destination):
            shutil.copytree(staging, destination)
            raise FileExistsError(errno.EEXIST, "exists", destination)

        with mock.patch.object(receive_solution.os.path, "lexists", side_effect=lexists), \
                mock.patch.object(receive_solution, "_publish_noreplace", racy_publish), \
                mock.patch.object(receive_solution, "_remove_staging",
                                  return_value="не удалось удалить собственный staging .staging-race"):
            with self.assertRaises(receive_solution.ReceiveError) as caught:
                receive_solution.receive_stream(io.BytesIO(payload), str(self.root))
        self.assertIn(".staging-race", str(caught.exception))
        self.assertTrue(release.is_dir())
        self.assertEqual((release / "dbt/models/m.sql").read_text(), "select 1\n")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root игнорирует права каталога")
    def test_remove_staging_reports_failure_without_absolute_path(self):
        staging = self.root / ASSIGNMENT / (receive_solution.STAGING_PREFIX + "fail")
        staging.mkdir(parents=True)
        (staging / "file").write_text("x")
        os.chmod(staging, 0o500)
        self.addCleanup(os.chmod, staging, 0o700)
        error = receive_solution._remove_staging(str(staging))
        self.assertIsNotNone(error)
        self.assertIn(".staging-fail", error)
        self.assertNotIn(str(self.tmp), error)

    def test_receiver_deadline_is_shorter_than_ssh_and_header_limits_match(self):
        self.assertLess(receive_solution.RECEIVE_TIMEOUT, deliver_solution.SSH_TIMEOUT)
        self.assertEqual(receive_solution.MAX_HEADER_BYTES,
                         deliver_solution.MAX_WIRE_HEADER_BYTES)


class _CancelAfterHeader:
    """Поток, который отдаёт заголовок, а на чтении тела отменяет приём."""

    def __init__(self, header):
        self._header = io.BytesIO(header)

    def readline(self, *args):
        return self._header.readline(*args)

    def read(self, *args):
        raise KeyboardInterrupt


class PrivateFileOwnerTests(unittest.TestCase):
    """Ожидаемый владелец state — `owner_uid`, если он задан, и в lstat, и в reopened fstat.

    Штатный путь установки входа идёт от root (`sudo python3 … install_entry.py install`), а state
    задания принадлежит пользователю `lab`: проверка только по `os.geteuid()` отвергала верный файл
    сообщением «подменён во время чтения». Права и владелец при этом не ослабляются."""

    def test_explicit_owner_uid_is_honoured_for_root_like_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "assignment.json")
            Path(path).write_text("{}")
            os.chmod(path, 0o600)
            owner = os.geteuid()
            with mock.patch.object(deliver_solution.os, "geteuid", return_value=owner + 1000):
                with self.assertRaises(deliver_solution.DeliveryError):
                    deliver_solution._read_private_file(path, "assignment-state", 4096)
                self.assertEqual(deliver_solution._read_private_file(
                    path, "assignment-state", 4096, owner_uid=owner), b"{}")

    def test_explicit_owner_uid_still_refuses_foreign_owner_and_other_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "assignment.json")
            Path(path).write_text("{}")
            os.chmod(path, 0o600)
            owner = os.geteuid()
            with self.assertRaises(deliver_solution.DeliveryError) as wrong_owner:
                deliver_solution._read_private_file(path, "assignment-state", 4096, owner_uid=owner + 1)
            self.assertIn("другому пользователю", str(wrong_owner.exception))
            os.chmod(path, 0o644)
            with self.assertRaises(deliver_solution.DeliveryError) as wrong_mode:
                deliver_solution._read_private_file(path, "assignment-state", 4096, owner_uid=owner)
            self.assertIn("0600", str(wrong_mode.exception))


if __name__ == "__main__":
    unittest.main()
