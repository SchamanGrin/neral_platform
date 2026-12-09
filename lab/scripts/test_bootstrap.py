"""Synthetic bootstrap tests: no sockets, external commands or candidate code."""
import importlib.util
import io
import json
from email.message import Message
from pathlib import Path
import ssl
import socket
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "candidate_bootstrap", Path(__file__).resolve().parents[1] / "template/larch_valley/bootstrap.py")
b = importlib.util.module_from_spec(SPEC)
previous = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    SPEC.loader.exec_module(b)
finally:
    sys.dont_write_bytecode = previous


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        for name in ("connect", "connect_ex"):
            guard = mock.patch.object(socket.socket, name, side_effect=AssertionError("network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.values = {key: "synthetic-'\"$()\\value" for key in b.REMOTE_FIELDS}
        self.local = dict(self.values, PAGE_PASSWORD="page-synthetic", CLICKHOUSE_URL="https://lab.test/clickhouse/")

    def response(self, raw=None, content_type="application/json", status=200):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.headers = Message()
        response.headers["Content-Type"] = content_type
        response.read.return_value = raw if raw is not None else json.dumps(self.values).encode()
        return response

    def fetch(self, response):
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(b.urllib.request, "build_opener", return_value=opener):
            value = b.fetch("https://lab.test", "page-synthetic")
        req = opener.open.call_args.args[0]
        self.assertNotIn("page-synthetic", req.full_url)
        self.assertEqual(req.full_url, "https://lab.test/candidate-credentials.json")
        return value

    def test_https_to_private_env_and_sql_process(self):
        (self.root / "assignment-context.json").write_text(json.dumps({
            "entry_url": "https://lab.test", "credentials_url": "https://lab.test/candidate-credentials.json"}))
        opener = mock.Mock()
        opener.open.return_value = self.response()
        with mock.patch.object(b, "ROOT", self.root), mock.patch.object(b.getpass, "getpass", return_value="page-synthetic"), mock.patch.object(b.urllib.request, "build_opener", return_value=opener), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(b.main([]), 0)
            self.assertNotIn("page-synthetic", out.getvalue())
            self.assertEqual((self.root / ".env").stat().st_mode & 0o777, 0o600)
            with mock.patch.object(b.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(b.main(["--run", "python3", "check_sql.py"]), 0)
                self.assertEqual(run.call_args.kwargs["env"]["PAGE_PASSWORD"], "page-synthetic")
                self.assertNotIn("shell", run.call_args.kwargs)

    def test_atomic_env_round_trip_and_existing_refusal(self):
        path = self.root / ".env"
        b.write_env(path, self.local)
        self.assertEqual(b.read_env(path), self.local)
        before = path.read_bytes()
        with self.assertRaises(b.Refused):
            b.write_env(path, self.local)
        self.assertEqual(path.read_bytes(), before)
        b.write_env(path, self.local, replace=True)
        self.assertEqual(list(self.root.glob(".env.bootstrap-*")), [])

    def test_symlink_permissions_partial_and_hardlink_rejected(self):
        path = self.root / ".env"
        target = self.root / "target"
        target.write_text("unchanged")
        path.symlink_to(target)
        with self.assertRaises(b.Refused):
            b.write_env(path, self.local, replace=True)
        self.assertEqual(target.read_text(), "unchanged")
        path.unlink()
        b.write_env(path, self.local)
        path.chmod(0o644)
        with self.assertRaises(b.Refused):
            b.read_env(path)
        path.chmod(0o600)
        path.write_text('PAGE_PASSWORD="partial"\n')
        with self.assertRaises(b.Refused):
            b.read_env(path)
        path.unlink()
        b.write_env(path, self.local)
        b.os.link(path, self.root / "linked")
        with self.assertRaises(b.Refused):
            b.read_env(path)

    def test_url_rejections(self):
        for url in ("http://lab.test", "https://u:p@lab.test", "https://lab.test/#x", "https://lab.test/path", "https://lab.test?x", "https://lab.test:bad", "https://lab.test\\@other", "https://lab.test\n", "https://@lab.test", "https://lab.test#", "https://lab.test?"):
            with self.subTest(url=url), self.assertRaises(b.Refused):
                b.origin(url)

    def test_response_rejections(self):
        invalid = [self.response(b"x" * (b.LIMIT + 1)), self.response(b"not-json"), self.response(b"[" * 2000 + b"]" * 2000),
                   self.response(content_type="text/html"), self.response(status=302),
                   self.response(json.dumps(dict(self.values, ADMIN_PASSWORD="no")).encode()),
                   self.response(json.dumps(dict(self.values, AIRFLOW_PASSWORD="x\nADMIN=yes")).encode())]
        for response in invalid:
            with self.assertRaises(b.Refused):
                self.fetch(response)

    def test_auth_tls_and_redirect_never_leak(self):
        for error in (urllib.error.HTTPError("https://secret", 401, "secret", {}, None),
                      ssl.SSLError("secret-password"), urllib.error.URLError("secret-password")):
            opener = mock.Mock()
            opener.open.side_effect = error
            with mock.patch.object(b.urllib.request, "build_opener", return_value=opener):
                with self.assertRaises(b.Refused) as caught:
                    b.fetch("https://lab.test", "secret-password")
                self.assertNotIn("secret", str(caught.exception))
                self.assertIn(caught.exception.category, {"auth-or-expired", "network-tls-or-format"})
        with self.assertRaises(b.Refused):
            b.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test")

    def test_duplicate_keys_and_invalid_values(self):
        for raw in (b'{"AIRFLOW_PASSWORD":"first","AIRFLOW_PASSWORD":"second"}',
                    json.dumps(dict(self.values, AIRFLOW_PASSWORD="")).encode(),
                    json.dumps(dict(self.values, AIRFLOW_PASSWORD=["command"])).encode()):
            with self.assertRaises(b.Refused):
                self.fetch(self.response(raw))

    def test_failure_does_not_create_env_or_print_secret(self):
        (self.root / "assignment-context.json").write_text(json.dumps({
            "entry_url": "https://lab.test", "credentials_url": "https://lab.test/candidate-credentials.json"}))
        with mock.patch.object(b, "ROOT", self.root), mock.patch.object(b.getpass, "getpass", return_value="secret-password"), mock.patch.object(b, "fetch", side_effect=b.Refused("secret-password")), mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(b.main([]), 2)
            self.assertFalse((self.root / ".env").exists())
            self.assertNotIn("secret-password", out.getvalue() + err.getvalue())

    def test_legacy_empty_context_requires_explicit_url(self):
        (self.root / "assignment-context.json").write_text(
            '{"entry_url":"","credentials_url":""}')
        with mock.patch.object(b, "ROOT", self.root), mock.patch.object(b.getpass, "getpass", return_value="page-synthetic") as prompt, mock.patch.object(b, "fetch", return_value=dict(self.values)) as fetch, mock.patch("sys.stdout", new_callable=io.StringIO), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(b.main([]), 2)
            prompt.assert_not_called()
            fetch.assert_not_called()
            self.assertEqual(b.main(["--entry-url", "https://lab.test"]), 0)
            fetch.assert_called_once_with("https://lab.test", "page-synthetic", None)

    def test_existing_env_refused_before_prompt_or_network(self):
        b.write_env(self.root / ".env", self.local)
        with mock.patch.object(b, "ROOT", self.root), mock.patch.object(b.getpass, "getpass") as prompt, mock.patch.object(b, "fetch") as fetch, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(b.main([]), 2)
            self.assertIn("existing-env", err.getvalue())
            prompt.assert_not_called()
            fetch.assert_not_called()

    def test_no_clobber_publication_race(self):
        path = self.root / ".env"
        original_link = b.os.link
        def competing_link(source, destination):
            destination.write_text("competing-file")
            return original_link(source, destination)
        with mock.patch.object(b.os, "link", side_effect=competing_link):
            with self.assertRaises(b.Refused):
                b.write_env(path, self.local)
        self.assertEqual(path.read_text(), "competing-file")
        self.assertEqual(list(self.root.glob(".env.bootstrap-*")), [])

    def test_ca_is_verified_and_no_proxy(self):
        context = ssl.create_default_context()
        opener = mock.Mock()
        opener.open.return_value = self.response()
        with mock.patch.object(b.ssl, "create_default_context", return_value=context) as create, mock.patch.object(b.urllib.request, "build_opener", return_value=opener) as build:
            b.fetch("https://lab.test", "pw", "test-ca.pem")
        create.assert_called_once_with(cafile="test-ca.pem")
        self.assertTrue(context.check_hostname)
        self.assertEqual(build.call_args.args[0].proxies, {})
