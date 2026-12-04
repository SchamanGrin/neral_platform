"""Локальные тесты клиента admin API Gitea (stdlib unittest, транспорт подменён).

Это FAKE evidence: проверяется логика клиента (путь, метод, заголовки, payload,
обработка отказов, санитизация), а не реальная совместимость с Gitea API.
Настоящие серверы и сеть не используются."""

import contextlib
import io
import contextlib
import json
import socket
import sys
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import gitea_api  # noqa: E402

TOKEN = "secret-token-DO-NOT-PRINT"
ENV = {"GITEA_URL": "https://gitea.example.test", "GITEA_ADMIN_TOKEN": TOKEN}
SHA = "a" * 40


class FakeTransport:
    """Очередь ответов: (status, body) или исключение. Записывает запросы."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "err", {}, io.BytesIO(b"secret body"))
        return status, json.dumps(body).encode("utf-8") if body is not None else b""


def make_client(transport, environ=None, timeout=5):
    client = gitea_api.GiteaClient.from_env(environ or ENV)
    client._transport = transport
    client.timeout = timeout
    return client


class NoSocketCase(unittest.TestCase):
    """Базовый класс: socket.create_connection и socket.connect запрещены в каждом тесте,
    случайный сетевой вызов падает с AssertionError."""

    def setUp(self):
        guard = mock.Mock(side_effect=AssertionError("real network is forbidden in tests"))
        for target, attr in ((socket, "create_connection"),
                             (socket.socket, "connect"), (socket.socket, "connect_ex")):
            patcher = mock.patch.object(target, attr, guard)
            patcher.start()
            self.addCleanup(patcher.stop)


def run_cli(argv, transport, environ=None):
    """Настоящий main() с настоящим GiteaClient.from_env; подменён только транспорт.
    transport=None оставляет настоящий _urllib_transport (opener подменяет тест)."""
    environ = ENV if environ is None else environ
    out, err = io.StringIO(), io.StringIO()
    real_transport = gitea_api.GiteaClient._urllib_transport
    patched = mock.patch.object(gitea_api.GiteaClient, "_urllib_transport", real_transport)
    if transport is not None:
        patched = mock.patch.object(gitea_api.GiteaClient, "_urllib_transport", transport)
    with mock.patch.dict(gitea_api.os.environ, environ, clear=True), patched:
        code = gitea_api.main(argv, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class HeadTest(NoSocketCase):
    def test_head_request_and_sha(self):
        t = FakeTransport((200, {"commit": {"id": SHA}}))
        self.assertEqual(make_client(t).head("asg-1"), SHA)
        req = t.requests[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(
            urllib.parse.urlsplit(req.full_url),
            urllib.parse.urlsplit("https://gitea.example.test/api/v1/repos/assignments/asg-1/branches/main"),
        )
        self.assertEqual(req.get_header("Authorization"), "token " + TOKEN)
        self.assertNotIn(TOKEN, req.full_url)

    def test_branch_missing_is_explicit(self):
        t = FakeTransport((404, None))
        with self.assertRaises(gitea_api.GiteaError) as ctx:
            make_client(t).head("asg-1")
        self.assertEqual(ctx.exception.code, 404)
        self.assertIn("branches/main", str(ctx.exception))

    def test_head_schema_error(self):
        t = FakeTransport((200, {"commit": {}}), (200, {"commit": {"id": "not-a-sha"}}))
        client = make_client(t)
        for _ in range(2):
            with self.assertRaisesRegex(gitea_api.GiteaError, "schema|invalid sha"):
                client.head("asg-1")

    def test_cli_head_prints_json(self):
        t = FakeTransport((200, {"commit": {"id": SHA}}))
        code, out, err = run_cli(["head", "asg-1"], t)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["sha"], SHA)
        self.assertEqual(err, "")


class RepoStatusTest(NoSocketCase):
    def test_status_available_minimal_output(self):
        t = FakeTransport((200, {
            "full_name": "assignments/asg-1", "private": True,
            "clone_url": "https://token:secret@gitea/x.git", "internal_tracker": {"x": 1},
        }))
        code, out, err = run_cli(["status", "asg-1"], t)
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc, {"available": True, "full_name": "assignments/asg-1", "private": True})
        self.assertNotIn("secret", out)
        req = t.requests[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(urllib.parse.urlsplit(req.full_url).path, "/api/v1/repos/assignments/asg-1")

    def test_status_repo_missing(self):
        t = FakeTransport((404, None))
        code, out, err = run_cli(["status", "asg-1"], t)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["available"], False)

    def test_status_forbidden_fails(self):
        t = FakeTransport((403, None))
        code, out, err = run_cli(["status", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("forbidden", err)

    def test_status_schema_error(self):
        t = FakeTransport((200, {"name": "x"}))
        with self.assertRaisesRegex(gitea_api.GiteaError, "schema"):
            make_client(t).repo_status("asg-1")


class SetStatusTest(NoSocketCase):
    def test_set_status_payload(self):
        t = FakeTransport((200, {"id": 7, "state": "success"}))
        doc = make_client(t).set_status("asg-1", SHA, "success", "deployed")
        self.assertEqual(doc, {"id": 7, "state": "success"})
        req = t.requests[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(
            urllib.parse.urlsplit(req.full_url).path,
            "/api/v1/repos/assignments/asg-1/statuses/" + SHA,
        )
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(req.data), {
            "state": "success",
            "target_url": "https://gitea.example.test/assignments/asg-1/commit/" + SHA,
            "description": "deployed",
            "context": "lab/deploy",
        })

    def test_set_status_repeat_appends_history(self):
        # Gitea хранит историю статусов: каждый POST добавляет запись с новым id,
        # итоговое состояние коммита — последний статус.
        t = FakeTransport((200, {"id": 1, "state": "success"}), (200, {"id": 2, "state": "error"}))
        client = make_client(t)
        self.assertEqual(client.set_status("asg-1", SHA, "success", "ok")["id"], 1)
        self.assertEqual(client.set_status("asg-1", SHA, "error", "deploy failed")["id"], 2)
        self.assertEqual(len(t.requests), 2)

    def test_cli_set_status(self):
        t = FakeTransport((200, {"id": 3, "state": "pending"}))
        code, out, err = run_cli(["set-status", "asg-1", SHA, "pending", "deploying"], t)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"id": 3, "state": "pending"})

    def test_invalid_state_rejected_before_request(self):
        t = FakeTransport()
        with self.assertRaisesRegex(gitea_api.GiteaError, "invalid state"):
            make_client(t).set_status("asg-1", SHA, "green", "x")
        self.assertEqual(t.requests, [])

    def test_invalid_description_rejected(self):
        t = FakeTransport()
        with self.assertRaisesRegex(gitea_api.GiteaError, "invalid description"):
            make_client(t).set_status("asg-1", SHA, "success", "x" * 256)
        self.assertEqual(t.requests, [])


class ValidationTest(NoSocketCase):
    def test_unsafe_identifiers_rejected_before_request(self):
        t = FakeTransport()
        client = make_client(t)
        for bad in ("../x", "a/b", "a?b", "", "a b", "%2e%2e", "x" * 65, "главк"):
            with self.assertRaisesRegex(gitea_api.GiteaError, "invalid assignment"):
                client.head(bad)
            with self.assertRaisesRegex(gitea_api.GiteaError, "invalid assignment"):
                client.set_status(bad, SHA, "success", "x")
        for bad_sha in ("abc", SHA.upper(), SHA[:-1], "a" * 41, "$(id)"):
            with self.assertRaisesRegex(gitea_api.GiteaError, "invalid sha"):
                client.set_status("asg-1", bad_sha, "success", "x")
        self.assertEqual(t.requests, [])

    def test_cli_invalid_identifier_nonzero_no_secret(self):
        code, out, err = run_cli(["head", "../other"], FakeTransport())
        self.assertEqual(code, 1)
        self.assertIn("invalid assignment", err)
        self.assertNotIn(TOKEN, err + out)

    def test_assignment_path_is_quoted(self):
        client = make_client(FakeTransport())
        self.assertEqual(client._repo_path("a-b_c"), "/api/v1/repos/assignments/a-b_c")


class FailureTest(NoSocketCase):
    def test_unauthorized_sanitized(self):
        t = FakeTransport((401, None))
        code, out, err = run_cli(["head", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("unauthorized", err)
        self.assertNotIn(TOKEN, err + out)
        self.assertNotIn("secret body", err)

    def test_server_error_sanitized(self):
        t = FakeTransport((500, None))
        code, out, err = run_cli(["head", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 500", err)
        self.assertNotIn(TOKEN, err + out)

    def test_redirect_not_followed_by_client(self):
        t = FakeTransport((302, None))
        code, out, err = run_cli(["head", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 302", err)
        self.assertNotIn(TOKEN, err + out)

    def test_timeout_sanitized(self):
        t = FakeTransport(TimeoutError("conn to https://x token " + TOKEN))
        code, out, err = run_cli(["status", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("transport error", err)
        self.assertNotIn(TOKEN, err + out)

    def test_urlerror_sanitized(self):
        t = FakeTransport(urllib.error.URLError("refused " + TOKEN))
        code, out, err = run_cli(["status", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("transport error", err)
        self.assertNotIn(TOKEN, err + out)

    def test_malformed_json(self):
        t = mock.Mock(return_value=(200, b"<html>not json " + TOKEN.encode()))
        code, out, err = run_cli(["head", "asg-1"], t)
        self.assertEqual(code, 1)
        self.assertIn("malformed JSON", err)
        self.assertNotIn(TOKEN, err + out)


class ConfigTest(NoSocketCase):
    def test_missing_env(self):
        for env in ({}, {"GITEA_URL": "https://x"}, {"GITEA_ADMIN_TOKEN": "t"}):
            code, out, err = run_cli(["status", "a"], FakeTransport(), env)
            self.assertEqual(code, 1)
            self.assertIn("is not set", err)

    def test_non_https_rejected(self):
        for url in ("http://gitea", "https://user:pw@gitea", "https://gitea?x=1"):
            with self.assertRaises(gitea_api.ConfigError):
                gitea_api.GiteaClient.from_env(dict(ENV, GITEA_URL=url))

    def test_bad_ca_file(self):
        with self.assertRaisesRegex(gitea_api.ConfigError, "GITEA_CA_FILE"):
            gitea_api.GiteaClient.from_env(dict(ENV, GITEA_CA_FILE="/nonexistent/ca.pem"))

    def test_ca_file_is_used_in_ssl_context(self):
        client = gitea_api.GiteaClient.from_env(ENV)
        self.assertIsNone(client._ssl_context)
        with mock.patch.object(gitea_api.ssl, "create_default_context", return_value="ctx") as cdc:
            client = gitea_api.GiteaClient.from_env(dict(ENV, GITEA_CA_FILE="/some/ca.pem"))
        cdc.assert_called_once_with(cafile="/some/ca.pem")
        self.assertEqual(client._ssl_context, "ctx")


class NoLeakTest(NoSocketCase):
    def test_urllib_transport_failure_is_sanitized(self):
        # Настоящий _urllib_transport, но opener подменён: socket не используется.
        client = gitea_api.GiteaClient.from_env(ENV)
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError("refused " + TOKEN)
        with mock.patch.object(gitea_api.urllib.request, "build_opener", return_value=opener) as bo:
            code, out, err = run_cli(["head", "asg-1"], None)
        bo.assert_called_once()
        self.assertEqual(code, 1)
        self.assertIn("transport error", err)
        self.assertNotIn(TOKEN, err + out)

    def test_no_network_on_import(self):
        with mock.patch.object(gitea_api.urllib.request, "build_opener") as bo:
            import importlib
            importlib.reload(gitea_api)
        bo.assert_not_called()


class HeadMalformedResponseTest(NoSocketCase):
    """Формы ответа /branches/main, на которых клиент падал с AttributeError (ревью C2 #12)."""

    MALFORMED = [
        {"commit": None},
        {"commit": []},
        {"commit": "abc"},
        {"commit": 1},
        {"commit": {"id": None}},
        {"commit": {"id": ["x"]}},
        {"commit": {"id": {"a": 1}}},
        [],
        "abc",
        None,
    ]

    def test_malformed_forms_raise_gitea_error(self):
        for body in self.MALFORMED:
            t = FakeTransport((200, body))
            with self.assertRaisesRegex(gitea_api.GiteaError, "schema"):
                make_client(t).head("asg-1")

    def test_malformed_forms_cli_rc1_no_traceback(self):
        for body in self.MALFORMED:
            t = FakeTransport((200, body))
            code, out, err = run_cli(["head", "asg-1"], t)
            self.assertEqual(code, 1, body)
            self.assertEqual(out, "", body)
            self.assertIn("schema error", err, body)
            self.assertNotIn("Traceback", err, body)
            self.assertNotIn(TOKEN, err, body)


class ConfigValidationRegressionTest(NoSocketCase):
    """Ревью C2 #12: malformed URL/port и не конечный timeout (раньше — ValueError/проходили)."""

    def test_malformed_url_is_config_error_without_leak(self):
        for url in ("https://[invalid", "https://host:bad", "https://host:0", "https://host:65536",
                    "https://host:-1", "https://host:99999999999999999999", "https://[::1]:x"):
            with mock.patch.dict(gitea_api.os.environ, dict(ENV, GITEA_URL=url), clear=True):
                with self.assertRaises(gitea_api.ConfigError) as ctx:
                    gitea_api.GiteaClient.from_env()
            self.assertNotIn(TOKEN, str(ctx.exception))
            self.assertIsNone(ctx.exception.__cause__)

    def test_cli_malformed_url_rc1(self):
        for url in ("https://[invalid", "https://host:bad"):
            code, out, err = run_cli(["head", "asg-1"], FakeTransport(), dict(ENV, GITEA_URL=url))
            self.assertEqual(code, 1)
            self.assertIn("GITEA_URL", err)
            self.assertNotIn("Traceback", err)

    def test_url_with_path_rejected_but_bare_port_kept(self):
        for url in ("https://h/x", "https://h/api/v1", "https://user@h", "https://h?x", "https://h#f"):
            with self.assertRaises(gitea_api.ConfigError):
                gitea_api.GiteaClient.from_env(dict(ENV, GITEA_URL=url))
        client = gitea_api.GiteaClient.from_env(dict(ENV, GITEA_URL="https://h.test:8443/"))
        self.assertEqual(client.base_url, "https://h.test:8443")

    def test_bad_timeout_rejected_before_transport(self):
        for value in ("nan", "inf", "-inf", "0", "-1", "-0.5"):
            t = FakeTransport()
            code, out, err = run_cli(["--timeout=" + value, "status", "asg-1"], t)
            self.assertEqual(code, 1, value)
            self.assertIn("--timeout", err, value)
            self.assertEqual(t.requests, [], value)


if __name__ == "__main__":
    unittest.main()
