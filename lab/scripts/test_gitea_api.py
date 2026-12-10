"""Локальные тесты клиента admin API Gitea (stdlib unittest, транспорт подменён).

Это FAKE evidence: проверяется логика клиента (путь, метод, заголовки, payload,
обработка отказов, санитизация), а не реальная совместимость с Gitea API.
Настоящие серверы и сеть не используются."""

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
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
        t = FakeTransport((200, {"id": 7, "status": "success"}))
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

    def test_set_status_real_gitea_null_state_is_schema_error(self):
        # Живой ответ Gitea 28.4.0 до исправления читался как {"id": N, "state": null}: ключа `state` нет.
        # Теперь отсутствие/некорректность `status` — явная ошибка схемы, ложный null наружу не отдаётся.
        t = FakeTransport((200, {"id": 9}))
        with self.assertRaises(gitea_api.GiteaError) as ctx:
            make_client(t).set_status("asg-1", SHA, "success", "deployed")
        self.assertIn("status response has no id/status", str(ctx.exception))
        t = FakeTransport((200, {"id": 9, "state": "success"}))
        with self.assertRaises(gitea_api.GiteaError):
            make_client(t).set_status("asg-1", SHA, "success", "deployed")

    def test_set_status_repeat_appends_history(self):
        # Gitea хранит историю статусов: каждый POST добавляет запись с новым id,
        # итоговое состояние коммита — последний статус.
        t = FakeTransport((200, {"id": 1, "status": "success"}), (200, {"id": 2, "status": "error"}))
        client = make_client(t)
        self.assertEqual(client.set_status("asg-1", SHA, "success", "ok")["id"], 1)
        self.assertEqual(client.set_status("asg-1", SHA, "error", "deploy failed")["id"], 2)
        self.assertEqual(len(t.requests), 2)

    def test_cli_set_status(self):
        t = FakeTransport((200, {"id": 3, "status": "pending"}))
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
        # Модуль загружается заново по файлу в отдельное имя: importlib.reload(gitea_api) пересоздавал
        # бы классы исключений в основном модуле, и последующие assertRaises(GiteaError) переставали
        # ловить исключения клиента (дефект теста, найден в круге 2).
        import importlib.util
        spec = importlib.util.spec_from_file_location("gitea_api_import_probe", gitea_api.__file__)
        probe = importlib.util.module_from_spec(spec)
        with mock.patch.object(gitea_api.urllib.request, "build_opener") as bo:
            spec.loader.exec_module(probe)
        bo.assert_not_called()
        self.assertIsNot(probe.GiteaError, gitea_api.GiteaError)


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


# ---- create-assignment / revoke / assignment-status (блок 2) ----
# Настоящая логика GiteaClient против stateful FakeGitea, воспроизводящего правила auth
# исходников Gitea v28.4.0: /users/{u}/tokens — только Basic admin, остальное — admin token.


ADMIN_BASIC = {"GITEA_ADMIN_USERNAME": "lab-admin", "GITEA_ADMIN_PASSWORD": "admin-pass-DO-NOT-PRINT"}
ENV_BASIC = dict(ENV, **ADMIN_BASIC)
DEPLOY_USER = "deploy-bot"


class FakeGitea:
    """Минимальная модель Gitea с состоянием: users (tokens, keys), orgs, repos (files, collaborators)."""

    def __init__(self, basic_enabled=True, admin_password=ADMIN_BASIC["GITEA_ADMIN_PASSWORD"]):
        self.basic_enabled = basic_enabled
        self.admin_password = admin_password
        self.users, self.repos, self.orgs = {}, {}, {}
        self.requests = []
        self.fail_once = None  # (method, path_suffix) -> GiteaError до обработки
        self.fail_after = None  # (method, path_suffix) -> GiteaError после обработки (потерянный ответ)
        self._id = 1000
        self._ids = iter(range(5000, 100000))

    def add_user(self, name, **fields):
        self.users[name] = dict({"login": name, "id": next(self._ids), "is_admin": False, "prohibit_login": False,
                                 "visibility": "public", "active": True, "tokens": [], "keys": []}, **fields)

    def _public_user(self, u):
        return {k: v for k, v in u.items() if k not in ("tokens", "keys", "password")}

    def add_token(self, name, token_id=None, value=None, scopes=("all",)):
        self._id = token_id if token_id is not None else self._id + 1
        self.users[name]["tokens"].append({"id": self._id, "name": "t%d" % self._id,
                                           "token": value, "scopes": list(scopes)})

    def add_key(self, name, key_id=None):
        self._id = key_id if key_id is not None else self._id + 1
        self.users[name]["keys"].append({"id": self._id, "key": "ssh-ed25519 AAA"})

    def _basic_user(self, req):
        auth = req.get_header("Authorization") or ""
        if not auth.startswith("Basic "):
            return None
        try:
            user, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return None
        target = self.users.get(user)
        return target if target is not None and target.get("password") == pw else None

    def _auth_ok(self, req, basic):
        auth = req.get_header("Authorization") or ""
        if basic:
            expected = "Basic " + base64.b64encode(("lab-admin:" + self.admin_password).encode()).decode()
            return self.basic_enabled and auth == expected
        return auth == "token " + TOKEN

    def _deploy_auth(self, req):
        """Не-admin PAT из /users/{u}/tokens: (user, token) или None (admin token/неизвестный)."""
        auth = req.get_header("Authorization") or ""
        if not auth.startswith("token ") or auth == "token " + TOKEN:
            return None
        value = auth[6:]
        for user in self.users.values():
            for tok in user.get("tokens", []):
                if tok.get("token") == value:
                    return user, tok
        return None

    def _handle_scoped(self, method, path, parts, unq, body, scoped):
        """Scoped PAT: только repo-маршруты, scope read:/write:repository и collaborator permission."""
        user, tok = scoped
        scopes = tok.get("scopes") or []
        if parts[0] == "admin":
            return 403, {"message": "admin scope required"}
        repo = self.repos.get("/".join(unq[1:3])) if parts[0] == "repos" and len(parts) >= 3 else None
        if repo is None:
            return 404, None
        perm = repo["collaborators"].get(user["login"])
        if perm is None:
            return 404, None
        if method == "GET":
            if not ({"read:repository", "write:repository", "all"} & set(scopes)):
                return 403, {"message": "read scope required"}
        else:
            if not ({"write:repository", "all"} & set(scopes)) or perm != "write":
                return 403, {"message": "write access required"}
        if len(parts) == 3 and method == "GET":
            return 200, {"id": repo["id"], "name": repo["name"], "private": repo["private"],
                         "owner": repo["owner"], "full_name": "assignments/" + repo["name"]}
        if parts[3] == "branches" and len(parts) == 5 and method == "GET":
            sha = repo["branches"].get(unq[4])
            return (200, {"name": unq[4], "commit": {"id": sha}}) if sha else (404, None)
        if parts[3] == "branches" and len(parts) == 4 and method == "POST":
            name, old = body.get("new_branch_name"), body.get("old_branch_name")
            if old not in repo["branches"]:
                return 404, None
            repo["branches"][name] = repo["branches"][old]
            return 201, {"name": name}
        if parts[3] == "branches" and len(parts) == 5 and method == "DELETE":
            if unq[4] not in repo["branches"]:
                return 404, None
            del repo["branches"][unq[4]]
            return 204, None
        return 403, {"message": "forbidden for scoped token"}

    def __call__(self, req):
        method, url = req.get_method(), req.full_url
        split = urllib.parse.urlsplit(url)
        path = split.path[len("/api/v1"):]
        query = dict(urllib.parse.parse_qsl(split.query))
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        auth = req.get_header("Authorization")
        self.requests.append((method, path, body, auth))
        if self.fail_once and self.fail_once[0] == method and path.endswith(self.fail_once[1]):
            self.fail_once = None
            raise gitea_api.GiteaError("gitea transport error: %s %s" % (method, path))
        status, doc = self._handle(req, method, path, query, body)
        if self.fail_after and self.fail_after[0] == method and path.endswith(self.fail_after[1]):
            self.fail_after = None
            raise gitea_api.GiteaError("gitea transport error: %s %s" % (method, path))
        data = b"" if doc is None else json.dumps(doc).encode("utf-8")
        if status >= 400:
            raise urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(data))
        return status, data

    def _handle(self, req, method, path, query, body):
        parts = path.strip("/").split("/")
        unq = [urllib.parse.unquote(p) for p in parts]
        # /users/{u}/tokens[/...] — только Basic (reqBasicOrRevProxyAuth), иначе admin token.
        # /users/{u}/tokens — только Basic admin; /user — аутентифицированный субъект (reqToken);
        # /users/{u} (профиль) читается анонимно и доказательством аутентификации не является.
        if method == "GET" and path == "/user":
            user = self._basic_user(req)
            if user is None:
                return 401, {"message": "token is required"}
            if user.get("prohibit_login"):
                return 403, {"message": "prohibited"}
            return 200, self._public_user(user)
        # Неверный Basic → 401 до любого обработчика (services/auth AuthShared).
        # /users/{u}/tokens — только Basic admin; scoped PAT deploy-пользователя — узкий набор
        # repo-маршрутов с проверкой scope и collaborator permission; остальное — admin token.
        basic_only = len(parts) >= 3 and parts[0] == "users" and parts[2] == "tokens"
        if basic_only:
            if not self._auth_ok(req, basic=True):
                return 401, {"message": "auth required"}
        else:
            scoped = self._deploy_auth(req)
            if scoped is not None:
                return self._handle_scoped(method, path, parts, unq, body, scoped)
            if not self._auth_ok(req, basic=False):
                return 401, {"message": "auth required"}
        page, limit = int(query.get("page", 1)), int(query.get("limit", 50))
        if parts[0] == "admin" and len(parts) > 2 and parts[1] == "users":
            u = self.users.get(parts[2])
        elif parts[0] == "users" and len(parts) > 1:
            u = self.users.get(parts[1])
        else:
            u = None
        if method == "POST" and path == "/admin/users":
            if body["username"] in self.users or body["username"] in self.orgs:
                return 422, {"message": "user already exists"}
            self.add_user(body["username"], visibility=body.get("visibility"), is_admin=body.get("admin"),
                          password=body.get("password"))
            return 201, self._public_user(self.users[body["username"]])
        if u is None and parts[0] in ("users", "admin"):
            return 404, None
        if method == "GET" and parts[0] == "users" and len(parts) == 2:
            return 200, self._public_user(u)
        if method == "GET" and parts[0] == "users" and len(parts) == 3 and parts[2] in ("tokens", "keys"):
            return 200, u[parts[2]][(page - 1) * limit:page * limit]
        if method == "POST" and parts[0] == "users" and len(parts) == 3 and parts[2] == "tokens":
            # reqBasicOrRevProxyAuth + reqSelfOrAdmin; sha1 (значение токена) отдаётся один раз.
            token_id = next(self._ids)
            value = "fake-pat-%d" % token_id
            tok = {"id": token_id, "name": body.get("name"), "token": value,
                   "scopes": body.get("scopes") or ["all"]}
            u["tokens"].append(tok)
            return 201, {"id": token_id, "name": tok["name"], "sha1": value, "scopes": tok["scopes"]}
        if method == "DELETE" and parts[0] == "users" and len(parts) == 4 and parts[2] == "tokens":
            before = len(u["tokens"])
            u["tokens"] = [t for t in u["tokens"] if t["id"] != int(parts[3])]
            return (204, None) if len(u["tokens"]) < before else (404, None)
        if method == "DELETE" and parts[0] == "admin" and len(parts) == 5 and parts[3] == "keys":
            before = len(u["keys"])
            u["keys"] = [k for k in u["keys"] if k["id"] != int(parts[4])]
            return (204, None) if len(u["keys"]) < before else (404, None)
        if method == "PATCH" and parts[0] == "admin" and len(parts) == 3:
            for k in ("prohibit_login", "admin", "active"):
                if k in body:
                    u[k] = body[k]
            return 200, self._public_user(u)
        if method == "GET" and parts[0] == "orgs" and len(parts) == 2:
            return (200, self.orgs[parts[1]]) if parts[1] in self.orgs else (404, None)
        if method == "GET" and parts[0] == "orgs" and len(parts) == 4 and parts[2] == "members":
            org = self.orgs.get(parts[1])
            if org is None:
                return 404, None
            return (204, None) if parts[3] in org.get("members", ()) else (404, None)
        if method == "POST" and path == "/orgs":
            if body["username"] in self.orgs or body["username"] in self.users:
                return 422, {"message": "already exists"}
            self.orgs[body["username"]] = {"username": body["username"], "visibility": body.get("visibility"),
                                           "members": []}
            return 201, self.orgs[body["username"]]
        if method == "POST" and parts[:3] == ["orgs", "assignments", "repos"]:
            full = "assignments/" + body["name"]
            if full in self.repos:
                return 422, {"message": "repo already exists"}
            self.repos[full] = {"id": next(self._ids), "name": body["name"], "private": body["private"],
                                "owner": {"login": "assignments"}, "collaborators": {}, "files": {},
                                "branches": {}}
            repo = self.repos[full]
            return 201, {"name": body["name"]}
        repo = self.repos.get("/".join(unq[1:3])) if parts[0] == "repos" and len(parts) >= 3 else None
        if repo is None:
            return 404, None
        if method == "GET" and len(parts) == 3:
            return 200, {"id": repo["id"], "name": repo["name"], "private": repo["private"], "owner": repo["owner"],
                         "full_name": "assignments/" + repo["name"]}
        if parts[3] == "branches" and len(parts) == 5 and method == "GET":
            sha = repo["branches"].get(unq[4])
            return (200, {"name": unq[4], "commit": {"id": sha}}) if sha else (404, None)
        if parts[3] == "branches" and len(parts) == 4 and method == "POST":
            name, old = body.get("new_branch_name"), body.get("old_branch_name")
            if old not in repo["branches"]:
                return 404, None
            if name in repo["branches"]:
                return 422, None
            repo["branches"][name] = repo["branches"][old]
            return 201, {"name": name}
        if parts[3] == "branches" and len(parts) == 5 and method == "DELETE":
            if unq[4] not in repo["branches"]:
                return 404, None
            del repo["branches"][unq[4]]
            return 204, None
        if parts[3] == "collaborators" and len(parts) == 5 and method == "PUT":
            if parts[4] not in self.users:
                return 422, None
            repo["collaborators"][parts[4]] = body.get("permission", "write")
            return 204, None
        if parts[3] == "collaborators" and len(parts) == 6 and method == "GET":
            perm = repo["collaborators"].get(parts[4])
            return (200, {"permission": perm, "role_name": perm}) if perm else (404, None)
        if parts[3] == "contents" and method in ("GET", "POST", "PUT"):
            rel = "/".join(unq[4:])
            files = repo["files"]
            if method == "GET":
                if rel not in files:
                    return 404, None
                return 200, {"type": "file", "encoding": "base64", "content": files[rel]["content"], "sha": files[rel]["sha"]}
            if method == "POST" and rel in files:
                return 422, {"message": "file already exists"}
            if method == "PUT":
                if rel not in files:
                    return 404, None
                if files[rel]["sha"] != body.get("sha"):
                    return 400, {"message": "sha mismatch"}
            content = base64.b64decode(body["content"]).decode("utf-8")
            files[rel] = {"content": body["content"], "sha": hashlib.sha1((rel + content).encode()).hexdigest()}
            return 201, {"commit": {"sha": files[rel]["sha"]}}
        return 404, None


def make_state_dir(test):
    root = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, root)
    return root


def make_client(fake, environ=ENV_BASIC):
    client = gitea_api.GiteaClient.from_env(environ)
    client._transport = fake
    client.timeout = 5
    return client


def make_template_dir(test):
    root = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, root)
    os.mkdir(os.path.join(root, ".git"))
    with open(os.path.join(root, ".git", "HEAD"), "w") as fh:
        fh.write("ref: refs/heads/main\n")
    os.mkdir(os.path.join(root, "dbt"))
    with open(os.path.join(root, "README.md"), "w") as fh:
        fh.write("# Assignment\n")
    with open(os.path.join(root, "dbt", "models.sql"), "w") as fh:
        fh.write("select 1\n")
    return root


def writes(fake, start=0):
    return [r for r in fake.requests[start:] if r[0] in ("POST", "PUT", "PATCH", "DELETE")]


class StateDirCase(NoSocketCase):
    def setUp(self):
        super().setUp()
        self.state_dir = make_state_dir(self)

    def _read_state(self, assignment):
        with open(os.path.join(self.state_dir, assignment + ".json")) as fh:
            return json.load(fh)


class CreateAssignmentTest(StateDirCase):

    def test_full_flow(self):
        fake = FakeGitea()
        client = make_client(fake)
        out = client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(out["user"], "cand-hw-01")
        self.assertTrue(out["org"] and out["private"])
        self.assertEqual(out["access"], "write")
        self.assertEqual((out["template_files"], out["template_files_changed"]), (2, 2))
        repo = fake.repos["assignments/hw-01"]
        self.assertEqual(sorted(repo["files"]), ["README.md", "dbt/models.sql"])
        self.assertEqual(repo["collaborators"], {"cand-hw-01": "write"})
        user = fake.users["cand-hw-01"]
        self.assertFalse(user["is_admin"])
        self.assertEqual(user["visibility"], "private")
        self.assertNotIn("password", json.dumps(out))
        # Секреты не в URL; пароль кандидата (случайный) не совпадает с admin.
        self.assertNotIn(TOKEN, json.dumps(out))
        self.assertNotEqual(user["password"], ADMIN_BASIC["GITEA_ADMIN_PASSWORD"])

    def test_persistent_submission_link_is_delivered_and_frozen(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        url = "https://submit.example.test/submission"
        client.create_assignment("hw-01", template, state_dir=self.state_dir, submission_url=url)
        readme = base64.b64decode(fake.repos["assignments/hw-01"]["files"]["README.md"]["content"]).decode()
        self.assertIn(url, readme)
        first = len(fake.requests)
        client.create_assignment("hw-01", template, state_dir=self.state_dir, submission_url=url)
        self.assertEqual(writes(fake, first), [])
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir,
                                     submission_url="https://other.test/submission")
        self.assertEqual(writes(fake, first), [])

    def test_explicit_entry_url_is_initial_template_intention(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir,
                                 entry_url="https://lab.example.test:8443/")
        repo = fake.repos["assignments/hw-01"]
        context = json.loads(base64.b64decode(repo["files"]["assignment-context.json"]["content"]))
        self.assertEqual(context, {"entry_url": "https://lab.example.test:8443",
                                   "credentials_url": "https://lab.example.test:8443/candidate-credentials.json"})
        first = len(fake.requests)
        client.create_assignment("hw-01", template, state_dir=self.state_dir,
                                 entry_url="https://lab.example.test:8443/")
        self.assertEqual(writes(fake, first), [])
        for url in (None, "https://other.test"):
            with self.assertRaises(gitea_api.GiteaError):
                client.create_assignment("hw-01", template, state_dir=self.state_dir, entry_url=url)
        self.assertEqual(writes(fake, first), [])

    def test_cli_create_passes_explicit_entry_url(self):
        template = make_template_dir(self)
        with mock.patch.object(gitea_api.GiteaClient, "create_assignment", return_value={}) as create:
            code, out, err = run_cli(["create-assignment", "hw-01", "--template-dir", template,
                                      "--entry-url", "https://lab.test"], FakeGitea())
        self.assertEqual(code, 0, err)
        create.assert_called_once_with("hw-01", template, entry_url="https://lab.test")

    def test_entry_url_cannot_modify_legacy_ready_repository(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir)
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir,
                                     entry_url="https://lab.test")
        self.assertEqual(writes(fake, first), [])

    def test_invalid_entry_urls_refused_before_mutations(self):
        fake = FakeGitea()
        client = make_client(fake)
        for url in ("http://lab.test", "https://u:p@lab.test", "https://lab.test/#f",
                    "https://lab.test/path", "https://lab.test?x", "https://lab.test:bad",
                    "https://@lab.test", "https://lab.test#", "https://lab.test?"):
            with self.assertRaises(gitea_api.GiteaError):
                client.create_assignment("hw-01", make_template_dir(self),
                                         state_dir=self.state_dir, entry_url=url)
        self.assertEqual(fake.requests, [])

    def test_repeat_after_ready_does_not_touch_template(self):
        # Повтор завершённого create не доставляет шаблон заново: ни одного запроса contents,
        # кандидатские изменения не затрагиваются.
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir)
        repo = fake.repos["assignments/hw-01"]
        repo["files"]["README.md"]["content"] = base64.b64encode(b"# Candidate work\n").decode()
        first = len(fake.requests)
        out = client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(out["template_files_changed"], 0)
        self.assertEqual([r for r in fake.requests[first:] if "/contents/" in r[1]], [])
        self.assertEqual(writes(fake, first), [])
        self.assertEqual(base64.b64decode(repo["files"]["README.md"]["content"]), b"# Candidate work\n")

    def test_repeat_with_changed_local_template_is_refused(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir)
        with open(os.path.join(template, "dbt", "models.sql"), "w") as fh:
            fh.write("select 2\n")
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(writes(fake, first), [])
        self.assertEqual(base64.b64decode(fake.repos["assignments/hw-01"]["files"]["dbt/models.sql"]["content"]),
                         b"select 1\n")

    def test_partial_initialization_resumes_only_on_pristine_files(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        fake.fail_once = ("POST", "/contents/dbt/models.sql")
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        repo = fake.repos["assignments/hw-01"]
        self.assertIn("README.md", repo["files"])
        self.assertNotIn("dbt/models.sql", repo["files"])
        out = client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(out["template_files_changed"], 1)
        self.assertIn("dbt/models.sql", repo["files"])

    def test_partial_initialization_stops_on_modified_file(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        fake.fail_once = ("POST", "/contents/dbt/models.sql")
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        repo = fake.repos["assignments/hw-01"]
        repo["files"]["README.md"]["content"] = base64.b64encode(b"# Candidate work\n").decode()
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(writes(fake, first), [])
        self.assertNotIn("dbt/models.sql", repo["files"])
        self.assertEqual(self._read_state("hw-01")["phase"], "planned")

    def test_lost_response_create_user_keeps_planned_password(self):
        # Пароль и идентичность запланированы ДО create; после потери ответа повтор использует
        # того же пользователя с тем же паролем (без повторного POST /admin/users).
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        real_handle = fake._handle

        def lost_after_create(req, method, path, query, body):
            status, doc = real_handle(req, method, path, query, body)
            if method == "POST" and path == "/admin/users":
                raise gitea_api.GiteaError("gitea transport error")
            return status, doc

        fake._handle = lost_after_create
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        fake._handle = real_handle
        planned = self._read_state("hw-01")
        self.assertEqual(planned["phase"], "planned")
        out = client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(out["user"], "cand-hw-01")
        self.assertEqual(len(fake.users), 1)
        # Сервер создал пользователя, ответ потерян: повтор не шлёт POST повторно, а сверяет id.
        self.assertEqual(len([r for r in fake.requests if r[1] == "/admin/users" and r[0] == "POST"]), 1)
        user = fake.users["cand-hw-01"]
        self.assertEqual(user["password"], planned["password"])
        self.assertNotIn(user["password"], json.dumps(out))
        self.assertNotEqual(user["password"], ADMIN_BASIC["GITEA_ADMIN_PASSWORD"])
        final = self._read_state("hw-01")
        self.assertEqual((final["user_id"], final["phase"]), (user["id"], "ready"))
        self.assertEqual(oct(os.stat(os.path.join(self.state_dir, "hw-01.json")).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(self.state_dir).st_mode & 0o777), "0o700")

    def test_refuses_foreign_user(self):
        fake = FakeGitea()
        fake.add_user("cand-hw-01", visibility="private")  # имя совпадает, владения в state нет
        client = make_client(fake)
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertTrue(all(r[0] == "GET" for r in fake.requests))  # до любых мутаций
        self.assertEqual(fake.orgs, {})
        self.assertFalse(fake.users["cand-hw-01"]["prohibit_login"])
    def test_refuses_blocked_user_after_revoke(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir)
        client.revoke("hw-01", state_dir=self.state_dir)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(cm.exception.code, 409)
        self.assertTrue(fake.users["cand-hw-01"]["prohibit_login"])

    def test_refuses_foreign_repo(self):
        fake = FakeGitea()
        fake.repos["assignments/hw-01"] = {"id": 7, "name": "hw-01", "private": True, "owner": {"login": "someone"}, "files": {}, "collaborators": {}}
        client = make_client(fake)
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(writes(fake), [])
        self.assertEqual(fake.repos["assignments/hw-01"]["collaborators"], {})
        self.assertEqual(fake.orgs, {})

    def test_refuses_non_private_repo(self):
        fake = FakeGitea()
        fake.repos["assignments/hw-01"] = {"id": 7, "name": "hw-01", "private": False, "owner": {"login": "assignments"}, "files": {}, "collaborators": {}}
        client = make_client(fake)
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(writes(fake), [])

    def test_long_assignment_id_username_hashed(self):
        fake = FakeGitea()
        client = make_client(fake)
        out = client.create_assignment("x" * 64, make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(len(out["user"]), 40)
        self.assertTrue(out["user"].startswith("cand-"))

    def test_invalid_assignment_id_rejected_before_request(self):
        fake = FakeGitea()
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("../x", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(fake.requests, [])

    def test_template_rejects_unsafe_paths(self):
        template = make_template_dir(self)
        files = gitea_api.load_template_files(template)
        self.assertEqual(sorted(rel for rel, _ in files), ["README.md", "dbt/models.sql"])  # .git пропущен
        os.symlink("/etc/passwd", os.path.join(template, "link"))
        self.assertEqual(len(gitea_api.load_template_files(template)), 2)  # symlink не читается
        os.remove(os.path.join(template, "dbt", "models.sql"))
        os.rmdir(os.path.join(template, "dbt"))
        gitea_api.load_template_files(template)

    def test_template_empty_rejected(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty)
        with self.assertRaises(gitea_api.GiteaError):
            gitea_api.load_template_files(empty)

    def test_cli_create_assignment(self):
        fake = FakeGitea()
        real_transport = gitea_api.GiteaClient._urllib_transport
        out, err = io.StringIO(), io.StringIO()
        env = dict(ENV_BASIC, GITEA_STATE_DIR=self.state_dir)
        with mock.patch.object(gitea_api.GiteaClient, "_urllib_transport", fake):
            code = gitea_api.main(["create-assignment", "hw-01", "--template-dir", make_template_dir(self)],
                                  environ=env, stdout=out, stderr=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["user"], "cand-hw-01")
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertNotIn(ADMIN_BASIC["GITEA_ADMIN_PASSWORD"], out.getvalue() + err.getvalue())


class RevokeTest(StateDirCase):

    def _created(self, fake):
        client = make_client(fake)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake.add_token("cand-hw-01")
        fake.add_token("cand-hw-01")
        fake.add_key("cand-hw-01")
        return client

    def test_revoke_blocks_deletes_tokens_and_keys(self):
        fake = FakeGitea()
        client = self._created(fake)
        out = client.revoke("hw-01", state_dir=self.state_dir)
        self.assertTrue(out["blocked"])
        self.assertFalse(out["active"])
        self.assertEqual((out["tokens_deleted"], out["keys_deleted"]), (2, 1))
        user = fake.users["cand-hw-01"]
        self.assertTrue(user["prohibit_login"])
        self.assertFalse(user["active"])
        self.assertEqual((user["tokens"], user["keys"]), ([], []))
        self.assertEqual(out["cookie"], gitea_api.COOKIE_UNVERIFIED)
        self.assertNotIn("blocked", out["cookie"])
        self.assertEqual(self._read_state("hw-01")["phase"], "revoked")
        # Токены удаляются только по Basic, остальное — только по admin token.
        for method, path, body, auth in fake.requests:
            if path.startswith("/users/cand-hw-01/tokens"):
                self.assertTrue(auth.startswith("Basic "))
            else:
                self.assertTrue(auth.startswith("token "))

    def test_revoke_repeat_is_safe(self):
        fake = FakeGitea()
        client = self._created(fake)
        client.revoke("hw-01", state_dir=self.state_dir)
        first = len(fake.requests)
        out = client.revoke("hw-01", state_dir=self.state_dir)
        self.assertEqual((out["tokens_deleted"], out["keys_deleted"]), (0, 0))
        self.assertTrue(out["blocked"])
        self.assertFalse(out["active"])
        # Повтор уже деактивированного аккаунта: PATCH идёт (идемпотентен), удалений нет.
        self.assertEqual([w[0] for w in writes(fake, first)], ["PATCH"])
        self.assertEqual(self._read_state("hw-01")["phase"], "revoked")

    def test_revoke_deactivates_in_single_patch_and_reads_back(self):
        # Имена полей — из исходников v28.4.0: EditUserOption `active`/`prohibit_login`, ответ `active`.
        fake = FakeGitea()
        client = self._created(fake)
        client.revoke("hw-01", state_dir=self.state_dir)
        patches = [b for m, p, b, _ in fake.requests if m == "PATCH"]
        self.assertEqual(patches, [{"prohibit_login": True, "active": False}])

    def test_revoke_state_revoking_precedes_every_mutation(self):
        # Необратимый маркер начала отзыва записан ДО PATCH; revoked — только после всех шагов.
        fake = FakeGitea()
        client = self._created(fake)
        seen = []
        real = fake._handle

        def spy(req, method, path, query, body):
            if method in ("PATCH", "DELETE"):
                seen.append(self._read_state("hw-01")["phase"])
            return real(req, method, path, query, body)

        fake._handle = spy
        client.revoke("hw-01", state_dir=self.state_dir)
        self.assertEqual(seen, ["revoking"] * 4)  # 1 PATCH + 2 токена + 1 ключ
        self.assertEqual(self._read_state("hw-01")["phase"], "revoked")

    def test_revoke_deactivation_not_confirmed_is_partial_not_revoked(self):
        # Сервер не подтвердил active=false строгим bool (или вернул не то поле):
        # завершённый отзыв не сообщается, PAT/ключи не удаляются, phase остаётся revoking.
        for bad in (True, None, "false", 0):
            with self.subTest(active=bad):
                fake = FakeGitea()
                self.state_dir = make_state_dir(self)  # изолированный state на вариант
                client = self._created(fake)
                real = fake._handle

                def no_confirm(req, method, path, query, body, bad=bad):
                    status, doc = real(req, method, path, query, body)
                    if method == "GET" and path == "/users/cand-hw-01":
                        doc = dict(doc, active=bad)
                    return status, doc

                fake._handle = no_confirm
                with self.assertRaises(gitea_api.PartialRevokeError) as cm:
                    client.revoke("hw-01", state_dir=self.state_dir)
                res = cm.exception.result
                self.assertFalse(res["blocked"])
                self.assertIsNone(res["active"])
                self.assertNotIn("cookie", res)
                self.assertEqual(self._read_state("hw-01")["phase"], "revoking")
                self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 2)
                self.assertEqual(len(fake.users["cand-hw-01"]["keys"]), 1)

    def test_revoke_partial_then_create_refused_then_repeat_completes(self):
        # Partial (нет Basic) → phase=revoking → create отказан без мутаций (и после ручного unblock)
        # → повтор revoke завершает до revoked; cookie остаётся unverified.
        fake = FakeGitea()
        client = make_client(fake, ENV)  # без GITEA_ADMIN_USERNAME/PASSWORD
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake.add_token("cand-hw-01")
        with self.assertRaises(gitea_api.PartialRevokeError) as cm:
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertTrue(cm.exception.result["blocked"])
        self.assertEqual(self._read_state("hw-01")["phase"], "revoking")
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError) as cm2:
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(cm2.exception.code, 409)
        # Ручное снятие block администратором не оживляет доступ: маркер необратим.
        fake.users["cand-hw-01"]["prohibit_login"] = False
        fake.users["cand-hw-01"]["active"] = True
        with self.assertRaises(gitea_api.GiteaError) as cm3:
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(cm3.exception.code, 409)
        self.assertEqual(writes(fake, first), [])
        self.assertEqual(self._read_state("hw-01")["phase"], "revoking")
        out = make_client(fake, ENV_BASIC).revoke("hw-01", state_dir=self.state_dir)
        self.assertEqual((out["tokens_deleted"], out["keys_deleted"]), (1, 0))
        self.assertEqual(self._read_state("hw-01")["phase"], "revoked")
        self.assertEqual(out["cookie"], gitea_api.COOKIE_UNVERIFIED)

    def test_revoke_without_basic_is_partial_and_blocks_first(self):
        fake = FakeGitea()
        client = make_client(fake, ENV)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake.add_token("cand-hw-01")
        with self.assertRaises(gitea_api.PartialRevokeError) as cm:
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertTrue(cm.exception.result["blocked"])
        self.assertTrue(fake.users["cand-hw-01"]["prohibit_login"])
        self.assertEqual(cm.exception.result["tokens_deleted"], 0)
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 1)

    def test_revoke_wrong_basic_password_is_partial(self):
        fake = FakeGitea(admin_password="other")
        client = self._created(fake)
        with self.assertRaises(gitea_api.PartialRevokeError):
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertTrue(fake.users["cand-hw-01"]["prohibit_login"])
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 2)

    def test_revoke_basic_disabled_on_server_is_partial(self):
        fake = FakeGitea(basic_enabled=False)
        client = self._created(fake)
        with self.assertRaises(gitea_api.PartialRevokeError):
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertTrue(fake.users["cand-hw-01"]["prohibit_login"])

    def test_revoke_paginates_tokens(self):
        fake = FakeGitea()
        client = self._created(fake)
        for _ in range(60):
            fake.add_token("cand-hw-01")
        out = client.revoke("hw-01", state_dir=self.state_dir)
        self.assertEqual(out["tokens_deleted"], 62)
        self.assertEqual(fake.users["cand-hw-01"]["tokens"], [])

    def test_revoke_without_state_refuses_before_any_request(self):
        # Имя cand-* без записи владения — не доказательство: чужой аккаунт не блокируется.
        fake = FakeGitea()
        fake.add_user("cand-hw-01", visibility="private")
        fake.add_token("cand-hw-01")
        client = make_client(fake)
        with self.assertRaises(gitea_api.OwnershipError) as cm:
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertNotIsInstance(cm.exception, gitea_api.PartialRevokeError)
        self.assertEqual(fake.requests, [])
        self.assertFalse(fake.users["cand-hw-01"]["prohibit_login"])
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 1)

    def test_revoke_refuses_when_server_user_id_differs_from_state(self):
        fake = FakeGitea()
        client = self._created(fake)
        state_path = os.path.join(self.state_dir, "hw-01.json")
        state = self._read_state("hw-01")
        state["user_id"] = state["user_id"] + 1
        client._save_state(state, self.state_dir)
        with self.assertRaises(gitea_api.OwnershipError):
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertFalse(fake.users["cand-hw-01"]["prohibit_login"])
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 2)

    def test_revoke_refuses_admin_matching_state(self):
        fake = FakeGitea()
        client = self._created(fake)
        fake.users["cand-hw-01"]["is_admin"] = True
        with self.assertRaises(gitea_api.OwnershipError):
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertFalse(fake.users["cand-hw-01"]["prohibit_login"])
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 2)

    def test_revoke_block_not_confirmed_fails_closed(self):
        fake = FakeGitea()
        client = self._created(fake)
        real = fake._handle

        def no_confirm(req, method, path, query, body):
            status, doc = real(req, method, path, query, body)
            if method == "GET" and path == "/users/cand-hw-01":
                doc = dict(doc, prohibit_login=False)
            return status, doc

        fake._handle = no_confirm
        # Блок 15: не подтверждённая дезактивация — partial (не полный отзыв) с необратимым маркером
        # revoking: PAT/ключи не тронуты, полный отзыв не сообщается, create больше не восстановит доступ.
        with self.assertRaises(gitea_api.PartialRevokeError) as cm:
            client.revoke("hw-01", state_dir=self.state_dir)
        self.assertFalse(cm.exception.result["blocked"])
        self.assertNotIn("cookie", cm.exception.result)
        self.assertEqual(self._read_state("hw-01")["phase"], "revoking")
        self.assertEqual(len(fake.users["cand-hw-01"]["tokens"]), 2)

    def test_cli_revoke_partial_rc1_prints_result(self):
        fake = FakeGitea()
        client = make_client(fake, ENV)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake.add_token("cand-hw-01")
        out, err = io.StringIO(), io.StringIO()
        env = dict(ENV, GITEA_STATE_DIR=self.state_dir)
        with mock.patch.object(gitea_api.GiteaClient, "_urllib_transport", fake):
            code = gitea_api.main(["revoke", "hw-01"], environ=env, stdout=out, stderr=err)
        self.assertEqual(code, 1)
        doc = json.loads(out.getvalue())
        self.assertTrue(doc["blocked"])
        self.assertFalse(doc["active"])
        self.assertFalse(doc.get("tokens_deleted"))
        self.assertNotIn("cookie", doc)  # неполный отзыв ничего не сообщает о cookie
        self.assertIn("revoke is incomplete", err.getvalue())
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())


class CreateReturnedFlagsTest(StateDirCase):

    def test_created_flags_and_password_not_changed_on_repeat(self):
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        client.create_assignment("hw-01", template, state_dir=self.state_dir)
        state = self._read_state("hw-01")
        self.assertEqual(client._ensure_user("cand-hw-01", dict(state), self.state_dir)["created"], False)
        before = fake.users["cand-hw-01"]["password"]
        fake.users["cand-hw-01"]["password"] = "changed-by-candidate"
        # Существующий пароль повторным create не меняется (user_id уже известен — пароль не проверяем).
        out = client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(out["template_files_changed"], 0)
        self.assertEqual(fake.users["cand-hw-01"]["password"], "changed-by-candidate")
        self.assertNotEqual(before, "changed-by-candidate")
        self.assertEqual([r for r in fake.requests if r[0] == "PATCH" and "/admin/users/" in r[1]], [])

    def test_ensure_user_reports_created_true_for_new(self):
        fake = FakeGitea()
        client = make_client(fake)
        state = {"user_id": None, "password": "pw-DO-NOT-PRINT", "assignment": "hw-01"}
        self.assertEqual(client._ensure_user("cand-hw-01", state, self.state_dir)["created"], True)
        self.assertEqual(client._ensure_user("cand-hw-01", state, self.state_dir)["created"], False)


class PasswordProofTest(StateDirCase):
    """Доказательство владения — только authenticated GET /user (reqToken), не публичный профиль."""

    def _lost_user_create(self, fake):
        real = fake._handle

        def lost(req, method, path, query, body):
            status, doc = real(req, method, path, query, body)
            if method == "POST" and path == "/admin/users":
                raise gitea_api.GiteaError("gitea transport error")
            return status, doc

        fake._handle = lost
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake._handle = real
        return client

    def test_foreign_same_name_user_with_public_profile_is_not_adopted(self):
        # Посторонний аккаунт с тем же именем: профиль /users/u читается, но пароль наш не принимает.
        fake = FakeGitea()
        fake.add_user("cand-hw-01", visibility="private", password="foreign-password")
        template = make_template_dir(self)
        digests = {rel: hashlib.sha256(content).hexdigest()
                   for rel, content in gitea_api.load_template_files(template)}
        state = {"assignment": "hw-01", "user": "cand-hw-01", "phase": "planned", "password": "our-planned",
                 "template": digests, "user_id": None, "repo_id": None}
        client = make_client(fake)
        client._save_state(state, self.state_dir)
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertTrue(all(r[0] == "GET" for r in fake.requests))
        # По профилю пароль не проверяется: единственный Basic-запрос — authenticated /user.
        self.assertEqual([r[1] for r in fake.requests if r[3].startswith("Basic ")], ["/user"])
        self.assertIsNone(self._read_state("hw-01")["user_id"])
        self.assertEqual(fake.users["cand-hw-01"]["password"], "foreign-password")

    def test_correct_password_confirms_authenticated_identity(self):
        fake = FakeGitea()
        client = self._lost_user_create(fake)
        planned = self._read_state("hw-01")
        out = client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(self._read_state("hw-01")["user_id"], fake.users["cand-hw-01"]["id"])
        self.assertEqual(fake.users["cand-hw-01"]["password"], planned["password"])
        auth = [r[3] for r in fake.requests if r[1] == "/user"]
        self.assertEqual(len(auth), 1)
        self.assertEqual(base64.b64decode(auth[0][6:]).decode(), "cand-hw-01:" + planned["password"])
        self.assertEqual(len([r for r in fake.requests if r[0] == "POST" and r[1] == "/admin/users"]), 1)
        self.assertNotIn(planned["password"], json.dumps(out))

    def test_wrong_password_is_refused(self):
        fake = FakeGitea()
        client = self._lost_user_create(fake)
        fake.users["cand-hw-01"]["password"] = "changed-on-server"
        first = len(fake.requests)
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(writes(fake, first), [])
        self.assertIsNone(self._read_state("hw-01")["user_id"])

    def test_blocked_user_is_not_adopted(self):
        fake = FakeGitea()
        client = self._lost_user_create(fake)
        fake.users["cand-hw-01"]["prohibit_login"] = True
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertIsNone(self._read_state("hw-01")["user_id"])

    def test_authenticated_id_mismatch_is_refused(self):
        fake = FakeGitea()
        client = self._lost_user_create(fake)
        real = fake._handle

        def other(req, method, path, query, body):
            status, doc = real(req, method, path, query, body)
            return (200, dict(doc, id=doc["id"] + 1)) if path == "/user" else (status, doc)

        fake._handle = other
        with self.assertRaises(gitea_api.OwnershipError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)


class SecureStateTest(StateDirCase):
    def _created_client(self):
        fake = FakeGitea()
        client = make_client(fake)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        return fake, client

    def test_existing_0755_directory_is_refused_not_chmodded(self):
        wide = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wide)
        os.chmod(wide, 0o755)
        fake = FakeGitea()
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", make_template_dir(self), state_dir=wide)
        self.assertIn("not changed", str(cm.exception))
        self.assertEqual(oct(os.lstat(wide).st_mode & 0o777), "0o755")
        self.assertEqual(os.listdir(wide), [])
        self.assertEqual(fake.requests, [])

    def test_0644_file_is_refused_without_reading(self):
        fake, client = self._created_client()
        path = os.path.join(self.state_dir, "hw-01.json")
        os.chmod(path, 0o644)
        with open(path, "w") as fh:
            fh.write("not json and not read")
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertIn("mode 600", str(cm.exception))
        self.assertNotIn("json", str(cm.exception).lower())
        self.assertEqual(fake.requests[first:], [])
        self.assertEqual(oct(os.lstat(path).st_mode & 0o777), "0o644")
        with open(path) as fh:
            self.assertEqual(fh.read(), "not json and not read")

    def test_symlink_file_is_refused_without_reading_target(self):
        fake, client = self._created_client()
        target_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, target_dir)
        target = os.path.join(target_dir, "target.json")
        with open(target, "w") as fh:
            fh.write("{}")
        os.chmod(target, 0o600)
        path = os.path.join(self.state_dir, "hw-01.json")
        os.remove(path)
        os.symlink(target, path)
        with self.assertRaises(gitea_api.GiteaError):
            client._load_state("hw-01", self.state_dir)
        self.assertTrue(os.path.islink(path))
        self.assertEqual(oct(os.lstat(target).st_mode & 0o777), "0o600")

    def test_symlinked_state_directory_is_refused(self):
        real_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, real_dir)
        link_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, link_dir)
        link = os.path.join(link_dir, "state")
        os.symlink(real_dir, link)
        fake = FakeGitea()
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=link)
        self.assertEqual(os.listdir(real_dir), [])
        self.assertEqual(fake.requests, [])

    def test_new_state_tree_is_created_700_600(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        target = os.path.join(base, "a", "b", "state")
        fake = FakeGitea()
        client = make_client(fake)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=target)
        for part in (os.path.join(base, "a"), os.path.join(base, "a", "b"), target):
            self.assertEqual(oct(os.lstat(part).st_mode & 0o777), "0o700", part)
        self.assertEqual(oct(os.lstat(os.path.join(target, "hw-01.json")).st_mode & 0o777), "0o600")
        self.assertEqual([n for n in os.listdir(target) if n.startswith(".state-")], [])

    def test_missing_state_dir_without_create_is_not_created(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        fake = FakeGitea()
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError):
            client.revoke("hw-01", state_dir=os.path.join(base, "absent"))
        self.assertEqual(os.listdir(base), [])
        self.assertEqual(fake.requests, [])

    def test_load_from_existing_0755_directory_is_refused(self):
        wide = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wide)
        os.chmod(wide, 0o755)
        client = make_client(FakeGitea())
        with self.assertRaises(gitea_api.GiteaError):
            client._load_state("hw-01", wide)
        self.assertEqual(oct(os.lstat(wide).st_mode & 0o777), "0o755")

    def test_load_from_missing_directory_is_no_state(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        client = make_client(FakeGitea())
        self.assertIsNone(client._load_state("hw-01", os.path.join(base, "absent")))
        self.assertEqual(os.listdir(base), [])

    def test_relative_state_dir_is_refused(self):
        fake = FakeGitea()
        client = make_client(fake)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", make_template_dir(self), state_dir="relative/state")
        self.assertEqual(fake.requests, [])


class ReadyRepeatTest(StateDirCase):
    def _ready(self):
        fake = FakeGitea()
        client = make_client(fake)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        return fake, client

    def _assert_refused_readonly(self, fake, client, exception=gitea_api.GiteaError):
        first = len(fake.requests)
        with self.assertRaises(exception):
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(writes(fake, first), [])

    def test_ready_repo_deleted(self):
        fake, client = self._ready()
        del fake.repos["assignments/hw-01"]
        self._assert_refused_readonly(fake, client)

    def test_ready_repo_replaced(self):
        fake, client = self._ready()
        fake.repos["assignments/hw-01"]["id"] += 1
        self._assert_refused_readonly(fake, client, gitea_api.OwnershipError)

    def test_ready_repo_made_public(self):
        fake, client = self._ready()
        fake.repos["assignments/hw-01"]["private"] = False
        self._assert_refused_readonly(fake, client)

    def test_ready_repo_owner_changed(self):
        fake, client = self._ready()
        fake.repos["assignments/hw-01"]["owner"] = {"login": "someone"}
        self._assert_refused_readonly(fake, client, gitea_api.OwnershipError)

    def test_ready_user_became_admin(self):
        fake, client = self._ready()
        fake.users["cand-hw-01"]["is_admin"] = True
        self._assert_refused_readonly(fake, client)

    def test_ready_collaborator_access_lost(self):
        fake, client = self._ready()
        fake.repos["assignments/hw-01"]["collaborators"].clear()
        self._assert_refused_readonly(fake, client)

    def test_revoked_phase_stays_revoked_after_manual_unblock(self):
        fake, client = self._ready()
        client.revoke("hw-01", state_dir=self.state_dir)
        # ручное снятие обеих блокировок администратором
        fake.users["cand-hw-01"]["prohibit_login"] = False
        fake.users["cand-hw-01"]["active"] = True
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(writes(fake, first), [])
        self.assertEqual([r for r in fake.requests[first:] if "/contents/" in r[1]], [])
        self.assertEqual(self._read_state("hw-01")["phase"], "revoked")

    def test_planned_with_prohibit_login_is_marked_revoked(self):
        # phase ещё planned, но аккаунт уже prohibit_login: доступ не восстанавливаем.
        fake = FakeGitea()
        client = make_client(fake)
        template = make_template_dir(self)
        fake.fail_once = ("POST", "/contents/dbt/models.sql")
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        fake.users["cand-hw-01"]["prohibit_login"] = True
        first = len(fake.requests)
        with self.assertRaises(gitea_api.GiteaError):
            client.create_assignment("hw-01", template, state_dir=self.state_dir)
        self.assertEqual(writes(fake, first), [])
        # Отзыв начат извне, но не завершён этим клиентом (PAT/ключи не удалены): не «revoked».
        self.assertEqual(self._read_state("hw-01")["phase"], "revoking")


class AssignmentStatusTest(StateDirCase):
    def test_status_schema_errors_are_explicit(self):
        fake = FakeGitea()
        client = make_client(fake)
        real = fake._handle

        def bad(req, method, path, query, body):
            status, doc = real(req, method, path, query, body)
            if method == "GET" and path == "/users/cand-hw-01":
                return 200, [1, 2, 3]
            if method == "GET" and path == "/repos/assignments/hw-01/collaborators/cand-hw-01/permission":
                return 200, "write"
            return status, doc

        fake._handle = bad
        with self.assertRaises(gitea_api.GiteaError) as cm:
            client.assignment_status("hw-01", state_dir=self.state_dir)
        self.assertIn("schema error", str(cm.exception))

    def test_status_permission_non_dict_is_ignored(self):
        fake = FakeGitea()
        client = make_client(fake)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        real = fake._handle

        def bad(req, method, path, query, body):
            status, doc = real(req, method, path, query, body)
            if path.endswith("/permission"):
                return 200, "write"
            return status, doc

        fake._handle = bad
        st = client.assignment_status("hw-01", state_dir=self.state_dir)
        self.assertIsNone(st["collaborator"])
        self.assertEqual(st["state"], "ready")
        self.assertTrue(st["owned"])


    def setUp(self):
        super().setUp()
        self.state_dir = make_state_dir(self)

    def test_status_before_and_after(self):
        fake = FakeGitea()
        client = make_client(fake)
        self.assertEqual(client.assignment_status("hw-01", state_dir=self.state_dir)["user_exists"], False)
        client.create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        st = client.assignment_status("hw-01", state_dir=self.state_dir)
        self.assertEqual((st["user_exists"], st["blocked"], st["collaborator"]), (True, False, "write"))
        self.assertTrue(st["repo"]["private"])
        client.revoke("hw-01", state_dir=self.state_dir)
        st = client.assignment_status("hw-01", state_dir=self.state_dir)
        self.assertEqual((st["blocked"], st["active"], st["is_admin"]), (True, False, False))
        self.assertEqual(st["state"], "revoked")
        self.assertNotIn(TOKEN, json.dumps(st))


class DeployAccessTest(StateDirCase):
    """Read-only deploy-идентичность git fetch (блок F): не-admin пользователь, collaborator read
    ровно на repo задания, один PAT read:repository, read-back и явные остановки."""

    def setUp(self):
        super().setUp()
        self.token_file = os.path.join(self.state_dir, "deploy-token")
        self.environ = dict(ENV_BASIC, GITEA_DEPLOY_USER=DEPLOY_USER,
                            GITEA_DEPLOY_TOKEN_FILE=self.token_file, GITEA_STATE_DIR=self.state_dir)

    def make(self, fake):
        return make_client(fake, self.environ)

    def seed_assignment(self, fake):
        self.make(fake).create_assignment("hw-01", make_template_dir(self), state_dir=self.state_dir)
        fake.repos["assignments/hw-01"]["branches"]["main"] = SHA
        return fake

    def state(self):
        with open(os.path.join(self.state_dir, gitea_api.DEPLOY_STATE_DIR,
                               gitea_api.DEPLOY_STATE_NAME)) as fh:
            return json.load(fh)

    def assignment_state(self, assignment_id):
        with open(os.path.join(self.state_dir, assignment_id + ".json")) as fh:
            return json.load(fh)

    def token_posts(self, fake):
        return [r for r in fake.requests if r[0] == "POST" and r[1].endswith("/tokens")]

    def test_prepares_read_only_deploy_identity(self):
        fake = self.seed_assignment(FakeGitea())
        out = self.make(fake).prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual((out["access"], out["read"], out["write"]), ("read", True, False))
        user = fake.users[DEPLOY_USER]
        self.assertFalse(user["is_admin"])
        self.assertNotEqual(user["password"], ADMIN_BASIC["GITEA_ADMIN_PASSWORD"])
        self.assertEqual(fake.repos["assignments/hw-01"]["collaborators"][DEPLOY_USER], "read")
        posts = self.token_posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2], {"name": "lab-ctl-deploy", "scopes": ["read:repository"]})
        self.assertTrue(posts[0][3].startswith("Basic "))  # PAT создаётся Basic admin, не admin-токеном
        st = os.lstat(self.token_file)
        self.assertEqual(st.st_mode & 0o777, 0o600)
        with open(self.token_file) as fh:
            value = fh.read().strip()
        self.assertEqual(value, user["tokens"][0]["token"])
        self.assertNotIn(value, json.dumps(out))
        self.assertNotIn(user["password"], json.dumps(out))
        # read-back действительно токеном deploy-пользователя, проба не оставила ветку
        probe = [r for r in fake.requests if r[0] == "POST" and r[1].endswith("/branches")][0]
        self.assertEqual(probe[3], "token " + value)
        self.assertEqual(list(fake.repos["assignments/hw-01"]["branches"]), ["main"])
        self.assertEqual(self.state()["token_id"], user["tokens"][0]["id"])

    def test_repeat_creates_no_second_token(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        first = client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        with open(self.token_file) as fh:
            value = fh.read()
        second = client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(first["token_id"], second["token_id"])
        self.assertEqual(len(self.token_posts(fake)), 1)
        self.assertEqual(len(fake.users[DEPLOY_USER]["tokens"]), 1)
        with open(self.token_file) as fh:
            self.assertEqual(fh.read(), value)

    def test_repeat_restores_missing_token_file_from_state(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        with open(self.token_file) as fh:
            value = fh.read()
        os.remove(self.token_file)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(len(self.token_posts(fake)), 1)
        with open(self.token_file) as fh:
            self.assertEqual(fh.read(), value)

    def test_token_missing_on_server_is_explicit_stop(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        fake.users[DEPLOY_USER]["tokens"].clear()
        with self.assertRaisesRegex(gitea_api.GiteaError, "missing on the gitea server"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(len(self.token_posts(fake)), 1)

    def test_lost_token_create_response_stops_without_second_token(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        fake.fail_after = ("POST", "/tokens")
        with self.assertRaises(gitea_api.GiteaError):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(len(fake.users[DEPLOY_USER]["tokens"]), 1)
        self.assertFalse(os.path.exists(self.token_file))
        self.assertIsNone(self.state()["token_id"])
        with self.assertRaisesRegex(gitea_api.GiteaError, "unrecorded deploy token"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(len(fake.users[DEPLOY_USER]["tokens"]), 1)
        self.assertEqual(len(self.token_posts(fake)), 1)

    def test_lost_user_create_response_is_recovered_by_password_proof(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        fake.fail_after = ("POST", "/admin/users")
        with self.assertRaises(gitea_api.GiteaError):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertIsNotNone(fake.users.get(DEPLOY_USER))
        self.assertIsNone(self.state()["user_id"])
        out = client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(out["user"], DEPLOY_USER)
        self.assertEqual(fake.users[DEPLOY_USER]["is_admin"], False)
        self.assertIsNotNone(self.state()["user_id"])

    def test_refuses_foreign_user_before_any_mutation(self):
        fake = FakeGitea()
        self.seed_assignment(fake)
        fake.add_user(DEPLOY_USER, password="someone-else")
        start = len(fake.requests)
        with self.assertRaises(gitea_api.OwnershipError):
            self.make(fake).prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(writes(fake, start), [])
        self.assertFalse(os.path.exists(self.token_file))

    def test_refuses_admin_account(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        fake.users[DEPLOY_USER]["is_admin"] = True
        with self.assertRaisesRegex(gitea_api.GiteaError, "site admin"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)

    def test_refuses_org_member(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        fake.orgs[gitea_api.ORG]["members"].append(DEPLOY_USER)
        with self.assertRaisesRegex(gitea_api.GiteaError, "member of org"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)

    def test_refuses_server_side_non_read_scope(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        fake.users[DEPLOY_USER]["tokens"][0]["scopes"] = ["all"]
        with self.assertRaisesRegex(gitea_api.GiteaError, "do not confirm read-only access"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(len(self.token_posts(fake)), 1)

    def test_insecure_token_file_refused_before_any_request(self):
        fake = self.seed_assignment(FakeGitea())
        with open(self.token_file, "w") as fh:
            fh.write("foreign\n")
        os.chmod(self.token_file, 0o644)
        start = len(fake.requests)
        with self.assertRaisesRegex(gitea_api.GiteaError, "mode 600"):
            self.make(fake).prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(fake.requests[start:], [])

    def test_foreign_token_file_content_is_not_overwritten(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        with open(self.token_file, "w") as fh:
            fh.write("another-value\n")
        with self.assertRaisesRegex(gitea_api.GiteaError, "does not contain the recorded deploy token"):
            client.prepare_deploy_access("hw-01", state_dir=self.state_dir)

    def test_identity_state_does_not_collide_with_assignment_named_deploy_identity(self):
        # assignment_id=deploy-identity — допустимый id; его state `<state>/deploy-identity.json`
        # не должен совпасть с identity state (отдельный подкаталог).
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.create_assignment("deploy-identity", make_template_dir(self), state_dir=self.state_dir)
        fake.repos["assignments/deploy-identity"]["branches"]["main"] = SHA
        assignment_before = self.assignment_state("deploy-identity")
        out = client.prepare_deploy_access("deploy-identity", state_dir=self.state_dir)
        self.assertEqual(out["assignment"], "deploy-identity")
        identity = self.state()
        self.assertEqual(identity["user"], DEPLOY_USER)
        self.assertEqual(self.assignment_state("deploy-identity"), assignment_before)
        self.assertNotIn("token", assignment_before)
        self.assertTrue(os.path.isdir(os.path.join(self.state_dir, gitea_api.DEPLOY_STATE_DIR)))

    def test_token_file_inside_identity_state_is_refused_before_request(self):
        fake = self.seed_assignment(FakeGitea())
        for token_file in (os.path.join(self.state_dir, gitea_api.DEPLOY_STATE_DIR,
                                        gitea_api.DEPLOY_STATE_NAME),
                           os.path.join(self.state_dir, gitea_api.DEPLOY_STATE_DIR, "deploy-token")):
            start = len(fake.requests)
            environ = dict(self.environ, GITEA_DEPLOY_TOKEN_FILE=token_file)
            with self.assertRaisesRegex(gitea_api.GiteaError, "deploy identity state"):
                make_client(fake, environ).prepare_deploy_access("hw-01", state_dir=self.state_dir)
            self.assertEqual(fake.requests[start:], [])
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, gitea_api.DEPLOY_STATE_DIR)))

    def test_token_file_that_is_assignment_state_is_refused_before_request(self):
        fake = self.seed_assignment(FakeGitea())
        start = len(fake.requests)
        environ = dict(self.environ, GITEA_DEPLOY_TOKEN_FILE=os.path.join(self.state_dir, "hw-01.json"))
        with self.assertRaisesRegex(gitea_api.GiteaError, "assignment state file"):
            make_client(fake, environ).prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(fake.requests[start:], [])
        self.assertNotIn("token", self.assignment_state("hw-01"))

    def test_write_probe_success_is_fatal_and_cleans_branch(self):
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        token = fake.users[DEPLOY_USER]["tokens"][0]
        token["scopes"] = ["write:repository"]
        fake.repos["assignments/hw-01"]["collaborators"][DEPLOY_USER] = "write"
        with self.assertRaisesRegex(gitea_api.GiteaError, "can write"):
            client._confirm_read_only("hw-01", token["token"])
        self.assertEqual(list(fake.repos["assignments/hw-01"]["branches"]), ["main"])

    def test_write_probe_with_failed_cleanup_names_remaining_branch(self):
        # Отказ удалить пробу при ошибочно выданных правах не скрывается: ошибка называет
        # безопасное имя оставшейся ветки, чтобы её можно было убрать адресно.
        fake = self.seed_assignment(FakeGitea())
        client = self.make(fake)
        client.prepare_deploy_access("hw-01", state_dir=self.state_dir)
        token = fake.users[DEPLOY_USER]["tokens"][0]
        token["scopes"] = ["write:repository"]
        fake.repos["assignments/hw-01"]["collaborators"][DEPLOY_USER] = "write"
        real = fake._handle

        def denial(req, method, path, query, body):
            if method == "DELETE" and "/branches/" in path:
                return 500, {"message": "cleanup failed"}
            return real(req, method, path, query, body)

        fake._handle = denial
        with self.assertRaisesRegex(gitea_api.GiteaError, "was not deleted") as cm:
            client._confirm_read_only("hw-01", token["token"])
        self.assertEqual(cm.exception.code, 409)
        message = str(cm.exception)
        self.assertIn("can write", message)
        self.assertIn("HTTP 500", message)
        probe = [b for b in fake.repos["assignments/hw-01"]["branches"] if b != "main"]
        self.assertEqual(len(probe), 1)
        self.assertIn(probe[0], message)
        self.assertTrue(probe[0].startswith(gitea_api.DEPLOY_BRANCH_PROBE_PREFIX))

    def test_invalid_deploy_user_config_rejected_before_request(self):
        fake = self.seed_assignment(FakeGitea())
        for bad in ("bad name", "../x", "a" * 41, ""):
            environ = dict(self.environ, GITEA_DEPLOY_USER=bad)
            start = len(fake.requests)
            with self.assertRaisesRegex(gitea_api.GiteaError, "GITEA_DEPLOY_USER"):
                make_client(fake, environ).prepare_deploy_access("hw-01", state_dir=self.state_dir)
            self.assertEqual(fake.requests[start:], [])

    def test_missing_basic_admin_rejected_before_mutation(self):
        fake = self.seed_assignment(FakeGitea())
        environ = {k: v for k, v in self.environ.items()
                   if k not in ("GITEA_ADMIN_USERNAME", "GITEA_ADMIN_PASSWORD")}
        start = len(fake.requests)
        with self.assertRaisesRegex(gitea_api.GiteaError, "Basic admin credentials"):
            make_client(fake, environ).prepare_deploy_access("hw-01", state_dir=self.state_dir)
        self.assertEqual(writes(fake, start), [])

    def test_cli_prepare_deploy_no_secrets(self):
        fake = self.seed_assignment(FakeGitea())
        code, out, err = run_cli(["prepare-deploy", "hw-01"], fake, environ=self.environ)
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual((doc["user"], doc["access"]), (DEPLOY_USER, "read"))
        secrets = [TOKEN, ADMIN_BASIC["GITEA_ADMIN_PASSWORD"], self.state()["password"],
                   fake.users[DEPLOY_USER]["tokens"][0]["token"]]
        for secret in secrets:
            self.assertNotIn(secret, out + err)


class LarchValleyTemplateTest(NoSocketCase):
    """Кандидатский комплект задания #37 (блок 2a) загружается СУЩЕСТВУЮЩИМ API шаблонов: тот же
    allowlist путей и лимиты, что у любого другого шаблона, без правок C2. Сеть и Gitea не нужны."""

    TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "template", "larch_valley")

    def test_template_loads_with_existing_api(self):
        files = gitea_api.load_template_files(self.TEMPLATE)
        names = sorted(rel for rel, _ in files)
        for required in ("README.md", "AGENTS.md", "docs/raw.md", "bi/api/main.py",
                         "bi/frontend/index.html", "bi/frontend/src/main.tsx", "logs.py"):
            self.assertIn(required, names, "в комплекте нет %s" % required)
        self.assertLess(sum(len(content) for _, content in files),
                        gitea_api.MAX_TEMPLATE_TOTAL_BYTES)
        self.assertTrue(all(len(content) <= gitea_api.MAX_TEMPLATE_FILE_BYTES for _, content in files))

    def test_candidate_skills_are_delivered_not_platform_instructions(self):
        files = dict(gitea_api.load_template_files(self.TEMPLATE))
        skill_paths = {".agents/skills/%s/SKILL.md" % name for name in
                       ("access", "sql", "bi", "etl", "diagnostics", "submission")}
        self.assertEqual({name for name in files if name.startswith(".agents/")}, skill_paths)
        index = files["AGENTS.md"].decode()
        for path in skill_paths:
            self.assertIn(path, index)
            self.assertIn(b"name:", files[path])
        self.assertNotIn(".agents/skills/dev-implement/SKILL.md", files)
        # Every relative Markdown link in the candidate kit resolves to a delivered file.
        for name, content in files.items():
            if not name.endswith(".md"):
                continue
            for target in re.findall(r"\]\(([^)]+)\)", content.decode()):
                if "://" not in target and not target.startswith("#"):
                    resolved = os.path.normpath(os.path.join(os.path.dirname(name), target))
                    self.assertIn(resolved, files, "%s: missing %s" % (name, target))

    def test_candidate_env_example_empty_and_git_ignore_contract(self):
        import subprocess
        files = dict(gitea_api.load_template_files(self.TEMPLATE))
        fields = files[".env.example"].decode().splitlines()
        self.assertEqual(fields, ["PAGE_PASSWORD=", "CLICKHOUSE_URL=",
                                  "CLICKHOUSE_CANDIDATE_PASSWORD=", "AIRFLOW_USERNAME=",
                                  "AIRFLOW_PASSWORD=", "GITEA_USERNAME=", "GITEA_PASSWORD=",
                                  "GITEA_REPOSITORY_URL="])
        with tempfile.TemporaryDirectory(prefix="lab-candidate-ignore-") as temp:
            with open(os.path.join(temp, ".gitignore"), "wb") as handle:
                handle.write(files[".gitignore"])
            subprocess.run(["git", "-C", temp, "init", "-q"], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for path in (".env", ".env.local", ".env.bootstrap-interrupted", "docs/.env", "docs/.env.dev",
                         "bi/.env.example", "bi/api/.env", "bi/frontend/src/.env.example"):
                result = subprocess.run(["git", "-C", temp, "check-ignore", path],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(result.returncode, 0, path)
            for path in (".env.example", "README.md", ".agents/skills/access/SKILL.md"):
                result = subprocess.run(["git", "-C", temp, "check-ignore", path],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(result.returncode, 1, path)

    def test_bi_starter_fits_deploy_allowlist(self):
        """bi/ starter проходит allowlist `lab.sh bi-deploy`: только api/*.py, index.html, src/** разрешённых
        расширений — иначе кандидат получит комплект, который платформа не задеплоит."""
        files = gitea_api.load_template_files(self.TEMPLATE)
        allowed_src = re.compile(r"frontend/src/[A-Za-z0-9_./-]+"
                                 r"\.(ts|tsx|css|json|svg|png|jpg|webp|woff|woff2|txt|md)$")
        for rel, _content in files:
            if not rel.startswith("bi/"):
                continue
            inner = rel[len("bi/"):]
            ok = (inner == "api/main.py" or (inner.startswith("api/") and inner.endswith(".py"))
                  or inner == "frontend/index.html" or allowed_src.fullmatch(inner))
            self.assertTrue(ok, "bi/ вне allowlist bi-deploy: %s" % rel)
        self.assertEqual([rel for rel, _ in files
                          if rel.endswith(("package.json", "Dockerfile")) or "/.env" in rel], [])

    def test_template_has_no_secrets_or_reference_solution(self):
        """В шаблоне нет секретов и эталонного решения demo (витрины, дашборда, готовых результатов)."""
        files = dict(gitea_api.load_template_files(self.TEMPLATE))
        self.assertEqual([rel for rel in files
                          if rel.endswith(("marts.sql", "dashboard.yaml", "api_marketing.sql"))], [])
        text = b"\n".join(files.values()).decode("utf-8")
        self.assertNotIn("$2a$", text, "bcrypt-хеш страницы в шаблоне")
        self.assertNotIn("$2y$", text)
        self.assertNotIn("GITEA_ADMIN_TOKEN", text)
        self.assertNotIn("CLICKHOUSE_LOADER_PASSWORD", text, "пароль загрузчика не должен упоминаться как поле")
