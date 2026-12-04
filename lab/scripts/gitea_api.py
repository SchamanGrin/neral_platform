#!/usr/bin/env python3
"""Единственный клиент admin API Gitea для lab-ctl (neral_platform#12).

Операции: head, status, set-status. Транспорт — stdlib urllib, токен — только
из окружения (GITEA_ADMIN_TOKEN), в header Authorization. Сетевых вызовов на
import нет. Репозиторий задания: assignments/<assignment_id>, ветка main.
"""

import argparse
import json
import math
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

ASSIGNMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ORG = "assignments"
BRANCH = "main"
# Статусы деплоя, которые понимает lab-ctl; Gitea хранит историю статусов.
STATES = ("pending", "success", "error", "failure")
DEFAULT_TIMEOUT = 10


class GiteaError(Exception):
    """Санитизированная ошибка: текст безопасен для печати, без токена и тела ответа."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class ConfigError(GiteaError):
    pass


def _validate_assignment(assignment_id):
    if not ASSIGNMENT_RE.fullmatch(assignment_id or ""):
        raise GiteaError("invalid assignment id: expected [A-Za-z0-9_-], 1-64 chars")
    return assignment_id


def _validate_sha(sha):
    if not SHA_RE.fullmatch(sha or ""):
        raise GiteaError("invalid sha: expected 40 hex characters")
    return sha


def _validate_state(state):
    if state not in STATES:
        raise GiteaError("invalid state: expected one of " + ", ".join(STATES))
    return state


class GiteaClient:
    """REST-клиент Gitea; context — строка (url, status) или APIException; transport — функция, вызываемая с Request."""

    def __init__(self, base_url, token, ca_file=None, timeout=DEFAULT_TIMEOUT, transport=None):
        if not token or any(c in token for c in "\r\n"):
            raise ConfigError("GITEA_ADMIN_TOKEN is empty or contains invalid characters")
        try:
            parsed = urllib.parse.urlsplit(base_url)
            # hostname/port вызывают ValueError на 'https://[invalid' и ':bad'.
            host, port, parsed = parsed.hostname, parsed.port, parsed
        except ValueError:
            raise ConfigError("GITEA_URL must be a bare https://host[:port] URL without path, "
                              "userinfo, query or fragment") from None
        if (parsed.scheme != "https" or not host or port is not None and not 1 <= port <= 65535
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
            raise ConfigError("GITEA_URL must be a bare https://host[:port] URL without path, "
                              "userinfo, query or fragment")
        self.base_url = "https://" + parsed.netloc.rstrip("/")
        self._token = token
        self.timeout = timeout
        self._transport = transport or self._urllib_transport
        self._ssl_context = ssl.create_default_context(cafile=ca_file) if ca_file else None

    @staticmethod
    def from_env(environ=None):
        environ = os.environ if environ is None else environ
        base_url = environ.get("GITEA_URL")
        token = environ.get("GITEA_ADMIN_TOKEN")
        ca_file = environ.get("GITEA_CA_FILE")
        if not base_url:
            raise ConfigError("GITEA_URL is not set")
        if not token:
            raise ConfigError("GITEA_ADMIN_TOKEN is not set")
        try:
            return GiteaClient(base_url, token, ca_file=ca_file)
        except (ssl.SSLError, OSError):
            # Не включаем текст исключения: путь CA может быть окружением.
            raise ConfigError("GITEA_CA_FILE cannot be loaded") from None

    def _urllib_transport(self, request):
        # Redirect не следуем: другой origin не должен получить Authorization.
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        handlers = [_NoRedirect()]
        if self._ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=self._ssl_context))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=self.timeout) as resp:
            return resp.status, resp.read()

    def _request(self, method, path, payload=None):
        body = None
        headers = {
            "Authorization": "token " + self._token,
            "Accept": "application/json",
        }
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        url = self.base_url + path
        # Путь строим только из валидированных идентификаторов; URL не содержит токен.
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            status, data = self._transport(req)
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc.code, method, path) from None
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError):
            raise GiteaError("gitea transport error: %s %s" % (method, path)) from None
        if not 200 <= status < 300:
            raise self._http_error(status, method, path)
        if not data:
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise GiteaError("gitea returned malformed JSON: %s %s" % (method, path)) from None

    @staticmethod
    def _http_error(status, method, path):
        # Тело ответа не печатаем: оно может содержать служебные данные.
        hints = {
            401: "unauthorized (check GITEA_ADMIN_TOKEN)",
            403: "forbidden",
            404: "not found (repo, branch or commit missing, or no access)",
        }
        hint = hints.get(status, "HTTP %d" % status)
        return GiteaError("gitea request failed: %s %s -> %s" % (method, path, hint), code=status)

    @staticmethod
    def _repo_path(assignment_id):
        return "/api/v1/repos/%s/%s" % (ORG, urllib.parse.quote(_validate_assignment(assignment_id), safe=""))

    def head(self, assignment_id):
        """SHA ветки main репозитория задания."""
        path = self._repo_path(assignment_id) + "/branches/" + BRANCH
        doc = self._request("GET", path)
        commit = doc.get("commit") if isinstance(doc, dict) else None
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not isinstance(sha, str):
            raise GiteaError("gitea schema error: branch response has no commit.id")
        return _validate_sha(sha)

    def repo_status(self, assignment_id):
        """(available: bool) — репозиторий существует и доступен admin-токену."""
        path = self._repo_path(assignment_id)
        try:
            doc = self._request("GET", path)
        except GiteaError as exc:
            if exc.code == 404:
                return {"available": False, "private": None}
            raise
        if not isinstance(doc, dict) or not isinstance(doc.get("full_name"), str):
            raise GiteaError("gitea schema error: repo response has no full_name")
        # Полные данные репозитория наружу не отдаём: только признак доступности.
        return {
            "available": True,
            "full_name": doc["full_name"],
            "private": bool(doc.get("private")),
        }

    def set_status(self, assignment_id, sha, state, description):
        """Commit status. Gitea хранит историю статусов коммита; повтор с тем же
        state добавляет ещё одну запись с тем же результатом и не портит состояние."""
        _validate_sha(sha)
        _validate_state(state)
        if not isinstance(description, str) or len(description) > 255:
            raise GiteaError("invalid description: string up to 255 characters expected")
        path = self._repo_path(assignment_id) + "/statuses/" + sha
        payload = {
            "state": state,
            "target_url": (self.base_url + "/" + ORG + "/" + assignment_id + "/commit/" + sha),
            "description": description,
            "context": "lab/deploy",
        }
        doc = self._request("POST", path, payload=payload)
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int):
            raise GiteaError("gitea schema error: status response has no id")
        return {"id": doc["id"], "state": doc.get("state")}


def _print_json(doc, stream):
    json.dump(doc, stream, ensure_ascii=False, indent=2)
    stream.write("\n")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="gitea_api",
        description="Admin API Gitea для lab-ctl: head, status, set-status.",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help="timeout одного HTTP-запроса, секунд (по умолчанию %g)" % DEFAULT_TIMEOUT,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_head = sub.add_parser("head", help="SHA ветки main репозитория задания")
    p_head.add_argument("assignment")
    p_status = sub.add_parser("status", help="доступность репозитория задания")
    p_status.add_argument("assignment")
    p_set = sub.add_parser("set-status", help="commit status репозитория задания")
    p_set.add_argument("assignment")
    p_set.add_argument("sha")
    p_set.add_argument("state", choices=STATES)
    p_set.add_argument("text")
    return parser


def main(argv=None, environ=None, stdout=None, stderr=None):
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    args = build_parser().parse_args(argv)
    try:
        if not (math.isfinite(args.timeout) and args.timeout > 0):
            raise GiteaError("invalid --timeout: finite positive number expected")
        client = GiteaClient.from_env(environ)
        client.timeout = args.timeout
        if args.command == "head":
            _print_json({"assignment": args.assignment, "branch": BRANCH,
                         "sha": client.head(args.assignment)}, stdout)
        elif args.command == "status":
            _print_json(client.repo_status(args.assignment), stdout)
        else:
            _print_json(client.set_status(args.assignment, args.sha, args.state, args.text), stdout)
    except GiteaError as exc:
        # Известная ошибка: сообщение уже санитизировано.
        stderr.write("error: %s\n" % exc)
        return 1
    return 0


if __name__ == "__main__":
    # Ниже main() исключений с секретами не бывает; на всякий случай без traceback.
    sys.exit(main())
