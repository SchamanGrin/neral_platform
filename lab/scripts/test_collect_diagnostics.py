"""Synthetic snapshots only: no Docker, sockets, secrets or candidate execution."""
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock

import collect_diagnostics as collector

TEMPLATE = Path(__file__).resolve().parents[1] / "template/larch_valley"
spec = importlib.util.spec_from_file_location("bootstrap", TEMPLATE / "bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
previous_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    spec.loader.exec_module(bootstrap)
finally:
    sys.dont_write_bytecode = previous_bytecode
sys.modules.setdefault("bootstrap", bootstrap)
spec = importlib.util.spec_from_file_location("candidate_logs", TEMPLATE / "logs.py")
client = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
try:
    spec.loader.exec_module(client)
finally:
    sys.dont_write_bytecode = previous_bytecode


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.page = self.state / "page"
        self.page.mkdir(mode=0o700)
        self.socket = mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network"))
        self.socket.start()
        self.addCleanup(self.socket.stop)

    def private(self, path, text):
        path.write_text(text)
        path.chmod(0o600)

    def binding(self):
        self.private(self.state / "diagnostics-binding.json", json.dumps({"assignment": "own", "project": "own-project"}))
        self.private(self.state / "secret.env", "POSTGRES_PASSWORD='synthetic-db'\nAIRFLOW_FERNET_KEY='synthetic-fernet'\n")
        self.private(self.state / "page-password", "synthetic-page\n")
        self.private(self.page / "candidate-credentials.json", json.dumps({"GITEA_PASSWORD": "synthetic-gitea"}))

    def publish(self, sources=None):
        return collector.publish(self.page, "own", sources or {"bi": "Traceback\n  failure\nSQL error\n"}, ["synthetic-db"])

    def test_bounded_subprocess_captures_both_streams_and_refuses_oversized(self):
        text = collector.run_bounded([sys.executable, "-c", "import sys; print('stdout'); print('stderr', file=sys.stderr)"])
        self.assertIn("stdout", text)
        self.assertIn("stderr", text)
        with mock.patch.object(collector, "LIMIT", 100):
            with self.assertRaises(collector.Refused):
                collector.run_bounded([sys.executable, "-c", "print('x' * 200)"])

    def test_known_secret_values_headers_and_url_credentials(self):
        self.binding()
        secrets = collector.secrets_from(self.state, self.page)
        raw = ("synthetic-db synthetic-fernet synthetic-page synthetic-gitea\n"
               "Authorization: Bearer synthetic-auth\nProxy-Authorization: Basic other\n"
               "Cookie: sid=token\nX-ClickHouse-Key: other-key\n"
               "postgresql://user:password@postgres/db")
        cleaned = collector.redact(raw, secrets)
        for value in ("synthetic-db", "synthetic-fernet", "synthetic-page", "synthetic-gitea",
                      "synthetic-auth", "Basic other", "sid=token", "other-key", "user:password"):
            self.assertNotIn(value, cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_pagination_lossless_multiline_redaction(self):
        raw = ("Traceback\nSQL error: synthetic-db\n" * 4000) + "Authorization: Basic token\nhttps://user:pass@example.invalid/x\n"
        manifest = self.publish({"bi": raw})
        names = manifest["sources"]["bi"]["pages"]
        self.assertGreater(len(names), 1)
        result = "".join(json.loads((self.page / "diagnostics" / name).read_text())["text"] for name in names)
        self.assertEqual(result, collector.redact(raw, ["synthetic-db"]))
        for secret in ("synthetic-db", "Basic token", "user:pass"):
            self.assertNotIn(secret, result)
        for file in (self.page / "diagnostics").iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(manifest["sources"]["bi"]["redacted"])

    def test_empty_failure_oversized_and_unavailable_differ(self):
        result = self.publish({"bi": "", "clickhouse": "x" * (collector.LIMIT + 1)})
        self.assertEqual(result["sources"]["bi"]["status"], "ok")
        self.assertTrue(result["sources"]["bi"]["empty"])
        self.assertEqual(result["sources"]["clickhouse"]["status"], "oversized")
        self.assertEqual(result["sources"]["airflow-scheduler"]["status"], "failed")
        self.assertEqual(result["sources"]["airflow-task"]["status"], "unavailable")
        self.assertIn("lost", result["gap"])
        self.assertEqual(result["stale_after_seconds"], 120)

    def test_atomic_manifest_failure_keeps_old_generation(self):
        self.publish()
        path = self.page / "diagnostics/manifest.json"
        old = path.read_bytes()
        real = os.replace
        def fail_manifest(src, dst):
            if Path(dst).name == "manifest.json":
                raise OSError("synthetic failure")
            return real(src, dst)
        with mock.patch.object(collector.os, "replace", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                self.publish({"bi": "new"})
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(list((self.page / "diagnostics").glob(".diagnostics-*")))

    def test_refresh_removes_only_known_old_pages(self):
        first = self.publish()
        second = self.publish()
        self.assertNotEqual(first["generation"], second["generation"])
        self.assertFalse((self.page / "diagnostics" / first["sources"]["bi"]["pages"][0]).exists())

    def test_private_symlink_hardlink_and_oversized_refused(self):
        path = self.state / "file"
        self.private(path, "data")
        link = self.state / "link"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            collector.read_private(link)
        os.link(path, self.state / "hard")
        with self.assertRaises(collector.Refused):
            collector.read_private(path)
        with self.assertRaises(collector.Refused):
            collector.read_private(path, 1)

    def test_collect_binding_and_all_fixed_services(self):
        self.binding()
        with mock.patch.object(collector, "docker_source", return_value="synthetic-db\n") as source:
            result = collector.collect(self.state, "own", "own-project")
        self.assertEqual(source.call_count, 4)
        self.assertEqual(set(c[0][1] for c in source.call_args_list), set(collector.SERVICES))
        for service in collector.SERVICES:
            self.assertEqual(result["sources"][service]["status"], "ok")
        with mock.patch.object(collector, "docker_source") as source:
            with self.assertRaises(collector.Refused):
                collector.collect(self.state, "other", "own-project")
            source.assert_not_called()
        with self.assertRaises(collector.Refused):
            collector.collect(self.state, "../own", "own-project")

    def test_inspect_ownership_and_no_dynamic_selectors(self):
        calls = []
        def run(command):
            calls.append(command)
            if command[1] == "ps":
                return "a" * 64
            if command[1] == "inspect":
                return json.dumps([{"Config": {"Labels": {"com.docker.compose.project": "foreign", "com.docker.compose.service": "bi"}},
                                    "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}}}])
            self.fail("must not read foreign logs")
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "bi", run)
        self.assertEqual(len(calls), 2)

    def test_docker_logs_fixed_command_and_retention_mismatch(self):
        info = {"Config": {"Labels": {"com.docker.compose.project": "own-project", "com.docker.compose.service": "bi"}},
                "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}}}
        calls = []
        def run(command):
            calls.append(command)
            if command[1] == "ps":
                return "a" * 64
            if command[1] == "inspect":
                return json.dumps([info])
            return "timestamp API error\\n"
        self.assertIn("API error", collector.docker_source("own-project", "bi", run))
        self.assertEqual(calls[-1], ["docker", "logs", "--timestamps", "a" * 64])
        info["HostConfig"]["LogConfig"]["Type"] = "journald"
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "bi", run)
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "foreign", run)

    def fetch_snapshot(self, entry, password, name, ca=None):
        return json.loads((self.page / "diagnostics" / name).read_text())

    def test_client_continuation_terminal_controls_wrong_assignment(self):
        self.publish({"bi": "line\n\x1b[31m\r\x00" * 3000})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            first = client.read_page("https://example.invalid", "secret", "own", "bi")
            self.assertIsNotNone(first["next"])
            second = client.read_page("https://example.invalid", "secret", "own", "bi", first["next"])
            self.assertIn("line", second["text"])
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "wrong", "bi")
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "bi", "../bad")
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "airflow-task")
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "bi", since="2020-01-01T00:00:00Z")
        text = client.safe_terminal(first["text"])
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\r", text)
        self.assertNotIn("\x00", text)

    def test_client_stale_and_expired_cursor(self):
        first = collector.publish(self.page, "own", {"bi": "data"}, [], now="2000-01-01T00:00:00+00:00")
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            self.assertTrue(client.read_page("https://example.invalid", "secret", "own", "bi")["stale"])
            self.publish()
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "bi", first["generation"] + ":0")

    def test_no_secret_stdout_and_partial_exit_code(self):
        import contextlib
        import io
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(collector, "collect", return_value=self.publish()), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = collector.main(["--state", str(self.state), "--assignment", "own", "--project", "own-project"])
        self.assertEqual(code, 2)
        with mock.patch.object(collector, "collect", side_effect=OSError("synthetic-secret")), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = collector.main(["--state", str(self.state), "--assignment", "own", "--project", "own-project"])
        self.assertEqual(code, 1)
        self.assertNotIn("synthetic-secret", output.getvalue() + errors.getvalue())

    def test_client_exit_codes_no_raw_errors(self):
        import contextlib
        import io
        values = {key: "synthetic-secret" for key in bootstrap.LOCAL_FIELDS}
        values["CLICKHOUSE_URL"] = "https://example.invalid/clickhouse/"
        result = {"text": "failure\x1b[31m\n", "stale": False, "next": None}
        for stale, expected in ((False, 0), (True, 2)):
            output, errors = io.StringIO(), io.StringIO()
            result["stale"] = stale
            with mock.patch.object(bootstrap, "read_env", return_value=values), mock.patch.object(client, "read_page", return_value=result), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                self.assertEqual(client.main(["--assignment", "own", "--service", "bi"]), expected)
            self.assertNotIn("\x1b", output.getvalue())
            self.assertIn("untrusted", errors.getvalue())
            self.assertNotIn("synthetic-secret", output.getvalue() + errors.getvalue())
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(bootstrap, "read_env", side_effect=OSError("synthetic-secret")), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(client.main(["--assignment", "own", "--service", "bi"]), 1)
        self.assertNotIn("synthetic-secret", errors.getvalue())
        self.assertEqual(output.getvalue(), "")

    def test_output_directory_symlink_and_lock_symlink_refused(self):
        target = self.state / "other"
        target.mkdir(mode=0o700)
        (self.page / "diagnostics").symlink_to(target, target_is_directory=True)
        with self.assertRaises(collector.Refused):
            self.publish()
        (self.page / "diagnostics").unlink()
        directory = self.page / "diagnostics"
        directory.mkdir(mode=0o700)
        (directory / ".lock").symlink_to(self.state / "secret.env")
        with self.assertRaises(OSError):
            self.publish()
        self.assertFalse((directory / "manifest.json").exists())

    def test_client_fetch_tls_redirect_auth_and_size(self):
        import urllib.error
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers.get_content_type.return_value = "application/json"
        response.read.return_value = b'{"text":"ok"}'
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(client.ssl, "create_default_context") as tls, mock.patch.object(client.urllib.request, "build_opener", return_value=opener) as build:
            self.assertEqual(client.fetch("https://example.invalid", "secret", "manifest.json", "synthetic-ca"), {"text": "ok"})
            tls.assert_called_once_with(cafile="synthetic-ca")
            self.assertTrue(any(isinstance(handler, bootstrap.NoRedirect) for handler in build.call_args.args))
            request = opener.open.call_args.args[0]
            self.assertNotIn("secret", request.full_url)
            self.assertTrue(request.get_header("Authorization").startswith("Basic "))
            response.read.return_value = b"x" * (client.LIMIT + 1)
            with self.assertRaises(bootstrap.Refused):
                client.fetch("https://example.invalid", "secret", "manifest.json")
            opener.open.side_effect = urllib.error.HTTPError("url", 401, "secret", {}, None)
            with self.assertRaises(bootstrap.Refused) as exc:
                client.fetch("https://example.invalid", "secret", "manifest.json")
            self.assertNotIn("secret", str(exc.exception))
        with self.assertRaises(bootstrap.Refused):
            bootstrap.NoRedirect().redirect_request(None, None, 302, "", {}, "https://foreign.invalid")
        with self.assertRaises(bootstrap.Refused):
            client.fetch("https://example.invalid", "secret", "../secret.env")


if __name__ == "__main__":
    unittest.main()
