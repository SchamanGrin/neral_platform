#!/usr/bin/env python3
"""Единственный клиент admin API Gitea для lab-ctl (neral_platform#12).

Операции: head, status, set-status, create-assignment, revoke, assignment-status.
Транспорт — stdlib urllib. Admin-токен — из GITEA_ADMIN_TOKEN (header `Authorization:
token …`); удаление personal access tokens кандидата требует Basic auth администратора
(GITEA_ADMIN_USERNAME / GITEA_ADMIN_PASSWORD, header `Authorization: Basic …`, только
для /users/{username}/tokens). Сетевых вызовов на import нет. Проверено по исходникам
Gitea v28.4.0 (см. lab/gitea/README.md). Репозиторий задания: assignments/<assignment_id>,
ветка main.
"""

import argparse
import base64
import hashlib
import json
import math
import os
import re
import secrets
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
MAX_TEMPLATE_FILE_BYTES = 1 * 1024 * 1024
MAX_TEMPLATE_TOTAL_BYTES = 20 * 1024 * 1024
MAX_TEMPLATE_FILES = 2000
PAGE_SIZE = 50
MAX_PAGES = 400
USERNAME_MAX = 40
TEMPLATE_COMMIT_MESSAGE = "lab: assignment template"


class GiteaError(Exception):
    """Санитизированная ошибка: текст безопасен для печати, без токена и тела ответа."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class ConfigError(GiteaError):
    pass


class PartialRevokeError(GiteaError):
    """Аккаунт заблокирован, но полный отзыв не подтверждён; result — что сделано."""

    def __init__(self, message, result):
        super().__init__(message)
        self.result = result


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

    def __init__(self, base_url, token, ca_file=None, timeout=DEFAULT_TIMEOUT, transport=None,
                 basic_user=None, basic_password=None):
        if basic_user is not None or basic_password is not None:
            if not basic_user or not basic_password or ":" in basic_user or basic_password.startswith(":") \
                    or any(c in basic_user + basic_password for c in "\r\n"):
                raise ConfigError("GITEA_ADMIN_USERNAME/GITEA_ADMIN_PASSWORD are invalid")
        self._basic = (basic_user, basic_password) if basic_user else None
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
        basic_user = environ.get("GITEA_ADMIN_USERNAME")
        basic_password = environ.get("GITEA_ADMIN_PASSWORD")
        if not base_url:
            raise ConfigError("GITEA_URL is not set")
        if not token:
            raise ConfigError("GITEA_ADMIN_TOKEN is not set")
        if bool(basic_user) != bool(basic_password):
            raise ConfigError("GITEA_ADMIN_USERNAME and GITEA_ADMIN_PASSWORD must be set together")
        try:
            return GiteaClient(base_url, token, ca_file=ca_file,
                               basic_user=basic_user, basic_password=basic_password)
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

    def _request(self, method, path, payload=None, basic=False):
        body = None
        if basic:
            if self._basic is None:
                raise ConfigError("Basic admin credentials (GITEA_ADMIN_USERNAME/GITEA_ADMIN_PASSWORD) "
                                  "are not set")
            pair = (self._basic[0] + ":" + self._basic[1]).encode("utf-8")
            auth = "Basic " + base64.b64encode(pair).decode("ascii")
        else:
            auth = "token " + self._token
        headers = {
            "Authorization": auth,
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
            401: "unauthorized (check GITEA_ADMIN_TOKEN, and GITEA_ADMIN_USERNAME/"
                  "GITEA_ADMIN_PASSWORD for token removal)",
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

    # ---- создание задания ----

    def _list_all(self, path, basic=False):
        """Пагинация page/limit; останавливается на короткой странице."""
        items = []
        for page in range(1, MAX_PAGES + 1):
            sep = "&" if "?" in path else "?"
            chunk = self._request("GET", "%s%spage=%d&limit=%d" % (path, sep, page, PAGE_SIZE), basic=basic)
            if not isinstance(chunk, list):
                raise GiteaError("gitea schema error: list response is not an array: %s" % path)
            items.extend(chunk)
            if len(chunk) < PAGE_SIZE:
                return items
        raise GiteaError("gitea list did not end within %d pages: %s" % (MAX_PAGES, path))

    def _ensure_org(self):
        try:
            doc = self._request("GET", "/api/v1/orgs/" + ORG)
        except GiteaError as exc:
            if exc.code != 404:
                raise
            self._request("POST", "/api/v1/orgs", payload={"username": ORG, "visibility": "private"})
            return {"created": True}
        if not isinstance(doc, dict) or doc.get("username") != ORG:
            raise GiteaError("gitea schema error: org response has no username")
        return {"created": False}

    def _ensure_user(self, username):
        created = False
        try:
            doc = self._request("GET", _user_path(username))
        except GiteaError as exc:
            if exc.code != 404:
                raise
            created = True
            # Пароль случайный и наружу не отдаётся: вход по паролю кандидату не нужен.
            self._request("POST", "/api/v1/admin/users", payload={
                "username": username,
                "email": username + "@assignments.invalid",
                "password": secrets.token_urlsafe(32),
                "must_change_password": False,
                "visibility": "private",
                "restricted": False,
                "admin": False,
            })
            doc = self._request("GET", _user_path(username))
        self._check_candidate(doc, username)
        return {"created": bool(doc.get("created")) is False and doc is not None, "is_admin": False}

    def _check_candidate(self, doc, username, for_create=True):
        """Имя должно совпадать; admin и публичный (чужой) аккаунт не трогаем ни в каком случае.
        Заблокированный (revoked) аккаунт create-assignment не присваивает — повтор запрещён."""
        if not isinstance(doc, dict) or doc.get("login") != username:
            raise GiteaError("gitea schema error: user response has no login")
        if doc.get("is_admin") or doc.get("visibility", "private") != "private":
            raise GiteaError("gitea user %s exists but is not an active candidate account" % username, code=409)
        if for_create and doc.get("prohibit_login"):
            raise GiteaError("gitea user %s is revoked (prohibit_login); create-assignment is not allowed "
                             "for a revoked assignment" % username, code=409)
        return doc

    def _ensure_repo(self, assignment_id):
        created = False
        path = self._repo_path(assignment_id)
        try:
            doc = self._request("GET", path)
        except GiteaError as exc:
            if exc.code != 404:
                raise
            created = True
            self._request("POST", "/api/v1/orgs/" + ORG + "/repos", payload={
                "name": assignment_id,
                "private": True,
                "auto_init": True,
                "default_branch": BRANCH,
                "readme": "Default",
            })
            doc = self._request("GET", path)
        owner = doc.get("owner") if isinstance(doc, dict) else None
        if not isinstance(owner, dict) or owner.get("login") != ORG or doc.get("name") != assignment_id:
            raise GiteaError("gitea repo exists but is not owned by " + ORG + ": " + assignment_id, code=409)
        if not doc.get("private"):
            raise GiteaError("gitea repo is not private: " + assignment_id, code=409)
        return {"created": created}

    def _upload_template(self, assignment_id, files):
        base = self._repo_path(assignment_id) + "/contents/"
        changed = 0
        for rel, content in files:
            encoded = base64.b64encode(content).decode("ascii")
            file_path = base + urllib.parse.quote(rel, safe="/")
            try:
                doc = self._request("GET", file_path + "?ref=" + BRANCH)
            except GiteaError as exc:
                if exc.code != 404:
                    raise
                doc = None
            payload = {"content": encoded, "branch": BRANCH, "message": TEMPLATE_COMMIT_MESSAGE}
            if doc is None:
                self._request("POST", file_path, payload=payload)
                changed += 1
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("sha"), str):
                raise GiteaError("gitea schema error: contents response has no sha")
            if doc.get("type") != "file":
                raise GiteaError("template path %s is not a file in repo" % rel, code=409)
            if (doc.get("encoding") == "base64" and isinstance(doc.get("content"), str)
                    and doc["content"].replace("\n", "") == encoded):
                continue
            payload["sha"] = doc["sha"]
            self._request("PUT", file_path, payload=payload)
            changed += 1
        return changed

    def _grant_write(self, assignment_id, username):
        path = self._repo_path(assignment_id) + "/collaborators/" + urllib.parse.quote(username, safe="")
        self._request("PUT", path, payload={"permission": "write"})
        doc = self._request("GET", path + "/permission")
        if not isinstance(doc, dict) or doc.get("permission") != "write" or doc.get("role_name") not in ("write", None):
            raise GiteaError("gitea did not confirm write-only collaborator access for %s" % username)
        return {"permission": "write"}

    def create_assignment(self, assignment_id, template_dir):
        """Создаёт/переиспользует org, кандидата и приватный repo, доставляет шаблон в main,
        даёт кандидату write только в этот repo. Повтор по устойчивым именам безопасен;
        чужие и отозванные (blocked) объекты не присваиваются — ошибка 409."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        files = load_template_files(template_dir)
        org = self._ensure_org()
        user = self._ensure_user(username)
        repo = self._ensure_repo(assignment_id)
        changed = self._upload_template(assignment_id, files)
        access = self._grant_write(assignment_id, username)
        return {
            "assignment": assignment_id,
            "org": org["created"],
            "user": username,
            "repo": "assignments/" + assignment_id,
            "private": True,
            "template_files": len(files),
            "template_files_changed": changed,
            "access": access["permission"],
        }

    # ---- отзыв ----

    def revoke(self, assignment_id):
        """Fail-closed: prohibit_login → удаление PAT (Basic admin) → удаление SSH-ключей.
        Повтор безопасен. Cookie-сессия не удаляется, но Gitea отвергает каждый запрос
        заблокированного пользователя; полный успех не сообщается, пока не подтверждены все шаги."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        result = {"assignment": assignment_id, "user": username, "blocked": False,
                  "tokens_deleted": 0, "keys_deleted": 0}
        try:
            doc = self._request("GET", _user_path(username))
        except GiteaError as exc:
            if exc.code == 404:
                raise GiteaError("assignment user not found: " + username) from None
            raise
        self._check_candidate(doc, username, for_create=False)  # чужой/admin — не трогаем
        self._request("PATCH", "/api/v1/admin/users/" + urllib.parse.quote(username, safe=""),
                      payload={"prohibit_login": True})
        doc = self._request("GET", _user_path(username))
        if not isinstance(doc, dict) or doc.get("prohibit_login") is not True or doc.get("is_admin"):
            raise GiteaError("gitea did not confirm prohibit_login for " + username)
        result["blocked"] = True
        try:
            if self._basic is None:
                raise GiteaError("Basic admin credentials are not set: personal access tokens not deleted")
            tokens = self._list_all("/api/v1/users/" + urllib.parse.quote(username, safe="") + "/tokens", basic=True)
            for token in tokens:
                if not isinstance(token, dict) or not isinstance(token.get("id"), int):
                    raise GiteaError("gitea schema error: token response has no id")
                self._request("DELETE", "/api/v1/users/%s/tokens/%d" % (urllib.parse.quote(username, safe=""), token["id"]), basic=True)
                result["tokens_deleted"] += 1
            if self._list_all("/api/v1/users/" + urllib.parse.quote(username, safe="") + "/tokens", basic=True):
                raise GiteaError("gitea did not confirm the list is empty")
            keys = self._list_all("/api/v1/users/" + urllib.parse.quote(username, safe="") + "/keys")
            for key in keys:
                if not isinstance(key, dict) or not isinstance(key.get("id"), int):
                    raise GiteaError("gitea schema error: key response has no id")
                self._request("DELETE", "/api/v1/admin/users/%s/keys/%d" % (urllib.parse.quote(username, safe=""), key["id"]))
                result["keys_deleted"] += 1
            if self._list_all("/api/v1/users/" + urllib.parse.quote(username, safe="") + "/keys"):
                raise GiteaError("gitea did not confirm the list is empty")
        except GiteaError as exc:
            raise PartialRevokeError("assignment %s is blocked, but revoke is incomplete: %s"
                                     % (assignment_id, exc), result) from None
        result["cookie"] = "blocked_by_prohibit_login (session record is not deleted)"
        return result

    def assignment_status(self, assignment_id):
        """Состояние назначения без credentials: аккаунт, repo, доступ."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        status = {"assignment": assignment_id, "user": username, "user_exists": False, "blocked": None,
                  "is_admin": None, "repo": None, "collaborator": None}
        try:
            doc = self._request("GET", _user_path(username))
        except GiteaError as exc:
            if exc.code == 404:
                status["repo"] = self.repo_status(assignment_id)
                return status
            raise
        status["user_exists"] = True
        status["blocked"] = bool(doc.get("prohibit_login"))
        status["is_admin"] = bool(doc.get("is_admin"))
        status["repo"] = self.repo_status(assignment_id)
        path = self._repo_path(assignment_id) + "/collaborators/" + urllib.parse.quote(username, safe="")
        try:
            perm = self._request("GET", path + "/permission")
        except GiteaError as exc:
            if exc.code != 404:
                raise
            perm = None
        status["collaborator"] = perm.get("permission") if isinstance(perm, dict) else None
        return status


def candidate_username(assignment_id):
    """Устойчивое имя кандидата: cand-<id>; при длине > 40 — хвост id заменяется hash."""
    _validate_assignment(assignment_id)
    name = "cand-" + assignment_id
    if len(name) <= USERNAME_MAX:
        return name
    return "cand-" + hashlib.sha256(assignment_id.encode("utf-8")).hexdigest()[:USERNAME_MAX - 5]


def _user_path(username):
    return "/api/v1/users/" + urllib.parse.quote(username, safe="")


def _validate_template_path(path):
    parts = path.split("/")
    if (not path or path.startswith("/") or "\\" in path or ":" in path
            or any(part in ("", ".", "..", ".git") for part in parts)):
        raise GiteaError("invalid template path: %r" % path)
    return path


def load_template_files(template_dir):
    """Читает доверенный локальный каталог шаблона в память: [(path, bytes)].
    Ничего не исполняет; .git и symlink пропускаются, лимиты — константы модуля."""
    files = []
    total = 0
    for root, dirs, names in os.walk(template_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git" and not os.path.islink(os.path.join(root, d)))
        for name in sorted(names):
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, template_dir).replace(os.sep, "/")
            _validate_template_path(rel)
            size = os.path.getsize(full)
            total += size
            if size > MAX_TEMPLATE_FILE_BYTES or total > MAX_TEMPLATE_TOTAL_BYTES:
                raise GiteaError("template is too large")
            with open(full, "rb") as fh:
                files.append((rel, fh.read(size)))
            if len(files) > MAX_TEMPLATE_FILES:
                raise GiteaError("template has too many files")
    if not files:
        raise GiteaError("template directory is empty")
    return files


def _print_json(doc, stream):
    json.dump(doc, stream, ensure_ascii=False, indent=2)
    stream.write("\n")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="gitea_api",
        description="Admin API Gitea для lab-ctl: head, status, set-status, create-assignment, "
                    "revoke, assignment-status.",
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
    p_create = sub.add_parser("create-assignment", help="org, кандидат, приватный repo из шаблона, write доступ")
    p_create.add_argument("assignment")
    p_create.add_argument("--template-dir", required=True, help="доверенный локальный каталог шаблона (без исполнения)")
    p_revoke = sub.add_parser("revoke", help="заблокировать аккаунт кандидата, удалить PAT и SSH-ключи")
    p_revoke.add_argument("assignment")
    p_astatus = sub.add_parser("assignment-status", help="состояние назначения без credentials")
    p_astatus.add_argument("assignment")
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
        elif args.command == "set-status":
            _print_json(client.set_status(args.assignment, args.sha, args.state, args.text), stdout)
        elif args.command == "create-assignment":
            _print_json(client.create_assignment(args.assignment, args.template_dir), stdout)
        elif args.command == "revoke":
            _print_json(client.revoke(args.assignment), stdout)
        else:
            _print_json(client.assignment_status(args.assignment), stdout)
    except PartialRevokeError as exc:
        # Аккаунт заблокирован, но полный отзыв не подтверждён: результат в stdout, ошибка в stderr, rc 1.
        _print_json(exc.result, stdout)
        stderr.write("error: %s\n" % exc)
        return 1
    except GiteaError as exc:
        # Известная ошибка: сообщение уже санитизировано.
        stderr.write("error: %s\n" % exc)
        return 1
    except OSError:
        stderr.write("error: cannot read template directory\n")
        return 1
    return 0


if __name__ == "__main__":
    # Ниже main() исключений с секретами не бывает; на всякий случай без traceback.
    sys.exit(main())
