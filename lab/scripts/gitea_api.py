#!/usr/bin/env python3
"""Единственный клиент admin API Gitea для lab-ctl (neral_platform#12).

Операции: head, status, set-status, create-assignment, prepare-deploy, revoke,
assignment-status.
Транспорт — stdlib urllib. Admin-токен — из GITEA_ADMIN_TOKEN (header `Authorization:
token …`); создание personal access token deploy-пользователя и удаление токенов
кандидата требуют Basic auth администратора (GITEA_ADMIN_USERNAME /
GITEA_ADMIN_PASSWORD, header `Authorization: Basic …`, только для
/users/{username}/tokens). Сетевых вызовов на import нет. Проверено по исходникам
Gitea v28.4.0 (см. lab/gitea/README.md). Репозиторий задания: assignments/<assignment_id>,
ветка main.
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import ssl
import stat
import tempfile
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
# Отзыв ранее выданной web cookie-сессии клиентом не доказан: живая проверка #12 блок 14 показала, что
# cookie переживает prohibit_login. Пока живой эксперимент не подтвердит эффект active=false, полный
# отзыв web-сессии не заявляется — это единственное честное значение поля `cookie` в результате revoke.
COOKIE_UNVERIFIED = "unverified (live check pending)"
# Read-only deploy-доступ для git fetch (neral_platform#37 блок F): отдельный не-admin
# пользователь GITEA_DEPLOY_USER, collaborator read ровно на repo задания и один PAT
# со scope read:repository. Значение токена хранится только в state 0600 (GITEA_STATE_DIR)
# и в GITEA_DEPLOY_TOKEN_FILE 0600; в stdout/ошибки не попадает.
DEPLOY_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
# Identity лежит в отдельном подкаталоге state: фиксированный файл `<state>/deploy-identity.json`
# совпадал бы со state задания с assignment_id=deploy-identity (`create_assignment` пишет
# `<state>/<assignment_id>.json`). Имя подкаталога не может совпасть с файлом state задания.
DEPLOY_STATE_DIR = "deploy-identity"
DEPLOY_STATE_NAME = "identity.json"
DEPLOY_TOKEN_NAME = "lab-ctl-deploy"
DEPLOY_TOKEN_SCOPE = "read:repository"
DEPLOY_TOKEN_MAX_BYTES = 4096
DEPLOY_BRANCH_PROBE_PREFIX = "lab-read-only-probe-"


class GiteaError(Exception):
    """Санитизированная ошибка: текст безопасен для печати, без токена и тела ответа."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class ConfigError(GiteaError):
    pass


class OwnershipError(GiteaError):
    """Объект с совпадающим именем существует, но защищённый state не доказывает владение."""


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
        self.state_dir = None  # каталог защищённого state назначений (GITEA_STATE_DIR)
        self.deploy_user = None  # GITEA_DEPLOY_USER: read-only пользователь для git fetch
        self.deploy_token_file = None  # GITEA_DEPLOY_TOKEN_FILE: файл 0600 с его токеном
        self._auth_uid = None  # ожидаемый id аутентифицированного пользователя для _password_is_ours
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
        state_dir = environ.get("GITEA_STATE_DIR")
        basic_user = environ.get("GITEA_ADMIN_USERNAME")
        basic_password = environ.get("GITEA_ADMIN_PASSWORD")
        if not base_url:
            raise ConfigError("GITEA_URL is not set")
        if not token:
            raise ConfigError("GITEA_ADMIN_TOKEN is not set")
        if bool(basic_user) != bool(basic_password):
            raise ConfigError("GITEA_ADMIN_USERNAME and GITEA_ADMIN_PASSWORD must be set together")
        try:
            client = GiteaClient(base_url, token, ca_file=ca_file,
                                 basic_user=basic_user, basic_password=basic_password)
            client.state_dir = state_dir or None
            client.deploy_user = environ.get("GITEA_DEPLOY_USER") or None
            client.deploy_token_file = environ.get("GITEA_DEPLOY_TOKEN_FILE") or None
            return client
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

    def _request(self, method, path, payload=None, basic=False, token=None):
        body = None
        if basic:
            if self._basic is None:
                raise ConfigError("Basic admin credentials (GITEA_ADMIN_USERNAME/GITEA_ADMIN_PASSWORD) "
                                  "are not set")
            pair = (self._basic[0] + ":" + self._basic[1]).encode("utf-8")
            auth = "Basic " + base64.b64encode(pair).decode("ascii")
        else:
            # token — read-only PAT deploy-пользователя для read-back; иначе admin-токен.
            auth = "token " + (token if token is not None else self._token)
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
        # Gitea v28.4.0 (подтверждено живьём, #12 blk14): в ответе POST statuses ключ статуса — `status`;
        # ключа `state` в ответе нет, старое чтение давало ложный `state: null` в stdout.
        if (not isinstance(doc, dict) or not isinstance(doc.get("id"), int)
                or doc.get("status") not in STATES):
            raise GiteaError("gitea schema error: status response has no id/status")
        return {"id": doc["id"], "state": doc["status"]}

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

    @staticmethod
    def _int_id(doc, what):
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int) or isinstance(doc.get("id"), bool):
            raise GiteaError("gitea schema error: %s response has no integer id" % what)
        return doc["id"]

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

    def _password_is_ours(self, username, password):
        """Доказательство владения после потерянного ответа create: Basic login/password кандидата к
        auth-required `GET /api/v1/user` (reqToken, v28.4.0), в ответе — сам аутентифицированный
        пользователь. Профиль `/users/{u}` читается анонимно и доказательством не является.
        True — только если authenticated login и id совпали; 2FA/блокировка/любая ошибка — False (STOP)."""
        pair = (username + ":" + password).encode("utf-8")
        req = urllib.request.Request(self.base_url + "/api/v1/user", method="GET", headers={
            "Authorization": "Basic " + base64.b64encode(pair).decode("ascii"), "Accept": "application/json"})
        try:
            status, data = self._transport(req)
            doc = json.loads(data.decode("utf-8")) if data else None
        except (GiteaError, ValueError, UnicodeDecodeError, OSError, urllib.error.URLError, ssl.SSLError):
            return False
        if status != 200 or not isinstance(doc, dict):
            return False
        try:
            return doc.get("login") == username and self._int_id(doc, "authenticated user") == self._auth_uid
        except GiteaError:
            return False

    def _get_user(self, username):
        try:
            doc = self._request("GET", _user_path(username))
        except GiteaError as exc:
            if exc.code == 404:
                return None
            raise
        if not isinstance(doc, dict) or doc.get("login") != username:
            raise GiteaError("gitea schema error: user response has no login")
        return doc

    def _ensure_user(self, username, state, state_dir=None):
        """Существующий аккаунт используем только при доказательстве владения (user_id в state).
        Пароль задаётся один раз при create и не меняется повторами."""
        doc = self._get_user(username)
        created = False
        if doc is not None and state.get("user_id") is None:
            raise OwnershipError("gitea user %s exists but is not owned by assignment state" % username)
        if doc is None:
            if state.get("user_id") is not None:
                raise GiteaError("assignment state has user_id but gitea user %s is missing" % username, code=409)
            self._request("POST", "/api/v1/admin/users", payload={
                "username": username,
                "email": username + "@assignments.invalid",
                "password": state["password"],
                "must_change_password": False,
                "visibility": "private",
                "restricted": False,
                "admin": False,
            })
            created = True
            doc = self._get_user(username)
        if doc.get("is_admin"):
            raise GiteaError("gitea user %s is a site admin, refusing" % username, code=409)
        uid = self._int_id(doc, "user")
        if state.get("user_id") is None:
            state["user_id"] = uid
            self._save_state(state, state_dir)
        elif state["user_id"] != uid:
            raise OwnershipError("gitea user %s id mismatch: state has another account" % username)
        return {"created": created, "prohibit_login": bool(doc.get("prohibit_login")),
                "active": doc.get("active") if isinstance(doc.get("active"), bool) else None}

    def _ensure_repo(self, assignment_id, state, state_dir=None):
        path = self._repo_path(assignment_id)
        try:
            doc = self._request("GET", path)
        except GiteaError as exc:
            if exc.code != 404:
                raise
            doc = None
        created = False
        if doc is not None and state.get("repo_id") is None:
            raise GiteaError("assignment state has no repo_id but gitea repo exists" % assignment_id, code=409)
        if doc is None:
            if state.get("repo_id") is not None:
                raise GiteaError("assignment state has repo_id but gitea repo is missing", code=409)
            self._request("POST", "/api/v1/orgs/" + ORG + "/repos", payload={
                "name": assignment_id,
                "private": True,
                # Без auto_init: пустой repo, первый коммит contents API создаёт main
                # (services/repository/files/update.go: ветка обязательна только если !repo.IsEmpty).
                "auto_init": False,
                "default_branch": BRANCH,
            })
            created = True
            doc = self._request("GET", path)
        owner = doc.get("owner") if isinstance(doc, dict) else None
        if not isinstance(owner, dict) or owner.get("login") != ORG or doc.get("name") != assignment_id:
            raise GiteaError("gitea repo exists but is not owned by " + ORG, code=409)
        if not doc.get("private"):
            raise GiteaError("gitea repo is not private", code=409)
        rid = self._int_id(doc, "repo")
        if state.get("repo_id") is None:
            state["repo_id"] = rid
            self._save_state(state, state_dir)
        elif state["repo_id"] != rid:
            raise OwnershipError("gitea repo id mismatch: state has another repository")
        return {"created": created}

    def _upload_template(self, assignment_id, state, files):
        """Доставляет шаблон только пока инициализация не завершена (phase != ready).
        Уже существующий файл возобновляется только при точном совпадении с исходным шаблоном
        state.template (кандидат мог его изменить) — иначе STOP без записи."""
        base = self._repo_path(assignment_id) + "/contents/"
        recorded = state["template"]
        changed = 0
        for rel, content in files:
            digest = hashlib.sha256(content).hexdigest()
            if recorded.get(rel) != digest:
                raise GiteaError("template %s differs from the recorded initial template; refusing to "
                                 "resume initialization" % rel, code=409)
            encoded = base64.b64encode(content).decode("ascii")
            file_path = base + urllib.parse.quote(rel, safe="/")
            try:
                doc = self._request("GET", file_path + "?ref=" + BRANCH)
            except GiteaError as exc:
                if exc.code != 404:
                    raise
                doc = None
            if doc is None:
                self._request("POST", file_path, payload={"content": encoded, "branch": BRANCH,
                                                          "message": TEMPLATE_COMMIT_MESSAGE})
                changed += 1
                continue
            if (not isinstance(doc, dict) or doc.get("type") != "file" or not isinstance(doc.get("sha"), str)
                    or doc.get("encoding") != "base64" or not isinstance(doc.get("content"), str)):
                raise GiteaError("gitea schema error: contents response for %s" % rel)
            if doc["content"].replace("\n", "") != encoded:
                raise GiteaError("repo file %s differs from the initial template (modified by someone); "
                                 "refusing to overwrite" % rel, code=409)
        return changed

    def _verify_ready(self, assignment_id, state):
        """Read-only подтверждение готового назначения: пользователь (id, не admin, не blocked),
        repo (id, owner, private), collaborator write. Несовпадение — STOP без мутаций и шаблона."""
        username = state["user"]
        user = self._get_user(username)
        if user is None or self._int_id(user, "user") != state.get("user_id"):
            raise OwnershipError("assignment state does not match gitea user %s" % username)
        if user.get("is_admin"):
            raise GiteaError("gitea user %s became a site admin; refusing" % username, code=409)
        if user.get("prohibit_login") or user.get("active") is False:
            raise GiteaError("assignment %s is revoked; create is not allowed" % assignment_id, code=409)
        repo = self._check_owned_repo(assignment_id, state)
        path = self._repo_path(assignment_id) + "/collaborators/" + urllib.parse.quote(username, safe="")
        try:
            perm = self._request("GET", path + "/permission")
        except GiteaError as exc:
            if exc.code == 404:
                raise GiteaError("assignment collaborator %s is missing" % username, code=409) from None
            raise
        if not isinstance(perm, dict) or perm.get("permission") != "write":
            raise GiteaError("assignment collaborator %s has no confirmed write access" % username, code=409)
        return repo

    def _check_owned_repo(self, assignment_id, state):
        try:
            doc = self._request("GET", self._repo_path(assignment_id))
        except GiteaError as exc:
            if exc.code == 404:
                raise GiteaError("assignment repo assignments/%s is missing" % assignment_id, code=409) from None
            raise
        owner = doc.get("owner") if isinstance(doc, dict) else None
        if not isinstance(owner, dict) or owner.get("login") != ORG or doc.get("name") != assignment_id:
            raise OwnershipError("gitea repo assignments/%s is not owned by %s" % (assignment_id, ORG))
        if not doc.get("private"):
            raise GiteaError("assignment repo assignments/%s is not private" % assignment_id, code=409)
        if self._int_id(doc, "repo") != state.get("repo_id"):
            raise OwnershipError("assignment repo assignments/%s id differs from state" % assignment_id)
        return doc

    def _grant_write(self, assignment_id, username):
        path = self._repo_path(assignment_id) + "/collaborators/" + urllib.parse.quote(username, safe="")
        self._request("PUT", path, payload={"permission": "write"})
        doc = self._request("GET", path + "/permission")
        if not isinstance(doc, dict) or doc.get("permission") != "write" or doc.get("role_name") not in ("write", None):
            raise GiteaError("gitea did not confirm write-only collaborator access for %s" % username)
        return {"permission": "write"}

    def create_assignment(self, assignment_id, template_dir, state_dir=None, entry_url=None,
                          submission_url=None):
        """Создаёт/использует org, кандидата и приватный repo, доставляет шаблон в main, даёт
        кандидату write только в этот repo. Намерение (пароль, исходный шаблон) записывается в
        state ДО мутаций; повтор завершённого create не доставляет шаблон заново; существующие
        объекты без записи владения не усыновляются (STOP до мутаций)."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        files = load_template_files(template_dir)
        if entry_url is not None:
            try:
                parsed = urllib.parse.urlsplit(entry_url)
                valid = (parsed.scheme == "https" and parsed.hostname and parsed.port != 0
                         and parsed.username is None and parsed.password is None
                         and "?" not in entry_url and "#" not in entry_url and parsed.path in ("", "/")
                         and not any(c.isspace() or ord(c) < 33 for c in entry_url)
                         and "\\" not in entry_url)
            except ValueError:
                valid = False
            if valid:
                try:
                    ipaddress.ip_address(parsed.hostname)
                except ValueError:
                    valid = len(parsed.hostname) <= 253 and all(
                        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                        for label in parsed.hostname.split("."))
            if not valid:
                raise GiteaError("entry URL must be an HTTPS origin without credentials or path")
            origin = entry_url.rstrip("/")
            context = json.dumps({"entry_url": origin,
                                  "credentials_url": origin + "/candidate-credentials.json"})
            files = [(rel, data) for rel, data in files if rel != "assignment-context.json"]
            files.append(("assignment-context.json", (context + "\n").encode()))
        if submission_url is not None:
            # This URL is an explicit operator input, never inferred from candidate content.
            from archive_diagnostics import _validate_origin, ArchiveError
            try:
                parsed = urllib.parse.urlsplit(submission_url)
                if parsed.path != "/submission" or parsed.query or parsed.fragment:
                    raise ArchiveError("invalid submission path")
                origin = _validate_origin(urllib.parse.urlunsplit(
                    (parsed.scheme, parsed.netloc, "", "", "")))
            except (ValueError, ArchiveError):
                raise GiteaError("submission URL must be HTTPS origin + /submission") from None
            link = origin + "/submission"
            files = [(rel, content + ("\n\n## Сдача задания\n\n"
                      "Срок, подтверждение сдачи и статус после остановки среды: "
                      "[Я закончил](%s). Вход — candidate и пароль страницы задания.\n" % link).encode()
                      if rel == "README.md" else content) for rel, content in files]
        digests = {rel: hashlib.sha256(content).hexdigest() for rel, content in files}
        state = self._load_state(assignment_id, state_dir)
        if state is None:
            state = {"assignment": assignment_id, "user": username, "phase": "planned",
                     "password": secrets.token_urlsafe(32), "template": digests,
                     "user_id": None, "repo_id": None}
            self._save_state(state, state_dir)
        elif state.get("user") != username or state.get("assignment") != assignment_id:
            raise GiteaError("assignment state does not match assignment id", code=409)
        if state.get("template") != digests:
            # Локальный шаблон изменён: уже запланированное намерение не переписываем.
            raise GiteaError("template changed since the assignment was planned; create is not repeated "
                             "with another template", code=409)
        if state.get("phase") in ("revoking", "revoked"):
            # Отзыв необратим этим клиентом: даже при ручном снятии prohibit_login/active доступ не
            # восстанавливаем. `revoking` — начатый, но не завершённый отзыв (частичный отказ):
            # права и логин не восстанавливаем, завершает его повторный revoke.
            raise GiteaError("assignment %s is revoked; create is not allowed" % assignment_id, code=409)
        if state.get("phase") == "ready":
            self._verify_ready(assignment_id, state)
            return {"assignment": assignment_id, "user": username, "repo": "assignments/" + assignment_id,
                    "private": True, "template_files": len(files), "template_files_changed": 0,
                    "access": "write", "credentials": "saved in assignment state (not printed)"}
        # Сверка существующих объектов ДО любых мутаций: чужие имена не усыновляются.
        existing_user = self._get_user(username)
        if existing_user is not None and state.get("user_id") is None:
            # Ответ POST /admin/users мог быть потерян. Единственное доступное доказательство, что
            # это наш аккаунт, — он принимает запланированный нами пароль (Basic auth кандидата).
            self._auth_uid = self._int_id(existing_user, "user")
            if not self._password_is_ours(username, state["password"]):
                self._auth_uid = None
                raise OwnershipError("gitea user %s exists but is not owned by assignment state" % username)
            state["user_id"] = self._int_id(existing_user, "user")
            self._save_state(state, state_dir)
        if existing_user is not None and existing_user.get("is_admin"):
            raise GiteaError("gitea user %s is a site admin, refusing" % username, code=409)
        try:
            existing_repo = self._request("GET", self._repo_path(assignment_id))
        except GiteaError as exc:
            existing_repo = None
            if exc.code != 404:
                raise
        if existing_repo is not None and state.get("repo_id") is None:
            raise OwnershipError("gitea repo assignments/%s exists but is not owned by assignment state; "
                                 "if its creation response was lost, resolve it manually" % assignment_id)
        self._ensure_org()
        user = self._ensure_user(username, state, state_dir)
        if user["prohibit_login"] or user["active"] is False:
            # Запрещён/деактивирован извне: доступ не восстанавливаем, отзыв считаем начатым.
            state["phase"] = "revoking"
            self._save_state(state, state_dir)
            raise GiteaError("assignment %s is revoked; create is not allowed" % assignment_id, code=409)
        self._ensure_repo(assignment_id, state, state_dir)
        changed = self._upload_template(assignment_id, state, files)
        access = self._grant_write(assignment_id, username)
        state["phase"] = "ready"
        self._save_state(state, state_dir)
        return {
            "assignment": assignment_id,
            "org": True,
            "user": username,
            "repo": "assignments/" + assignment_id,
            "private": True,
            "template_files": len(files),
            "template_files_changed": changed,
            "access": access["permission"],
            "credentials": "saved in assignment state (not printed)",
        }

    # ---- отзыв ----

    # Отзыв web-сессии: оба флага стоят в одном выражении запрета входа Gitea v28.4.0
    # (routers/common/auth.go CheckSignedInUser: LoginIsProhibited = !IsActive || ProhibitLogin).
    # Имена полей — `active` (modules/structs/admin_user.go EditUserOption.Active,
    # modules/structs/user.go User.IsActive json:"active") и `prohibit_login`; `is_active` нет.

    def _deactivate_user(self, username):
        """Штатный admin edit: prohibit_login=true и active=false одним PATCH, затем read-back.
        Возвращает True, только если повторный GET подтвердил ОБА флага строгими bool.
        False — сервер не подтвердил дезактивацию (schema/чужое поле): полное завершение невозможно."""
        self._request("PATCH", "/api/v1/admin/users/" + urllib.parse.quote(username, safe=""),
                      payload={"prohibit_login": True, "active": False})
        doc = self._get_user(username)
        if not isinstance(doc, dict) or doc.get("is_admin"):
            return False
        return doc.get("prohibit_login") is True and doc.get("active") is False

    def revoke(self, assignment_id, state_dir=None):
        """Fail-closed: сверка владения → phase=revoking (до PATCH) → prohibit_login+active=false
        с read-back → удаление PAT (Basic admin) и SSH-ключей с подтверждением пустых списков →
        phase=revoked. Чужой аккаунт без записи владения не блокируется. Повтор безопасен и
        завершает начатый отзыв. Отзыв ранее выданной web cookie-сессии этим клиентом НЕ доказан
        (живая проверка #12 блок 14 опровергла запрет только по prohibit_login): результат
        сообщает cookie=unverified, полный отзыв C2 не заявляется."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        state = self._load_state(assignment_id, state_dir)
        if state is None:
            raise OwnershipError("no assignment state for %s: refusing to revoke an unowned account" % assignment_id)
        if state.get("user") != username or state.get("user_id") is None:
            raise OwnershipError("assignment state does not prove ownership of user %s" % username)
        result = {"assignment": assignment_id, "user": username, "blocked": False, "active": None,
                  "tokens_deleted": 0, "keys_deleted": 0}
        doc = self._get_user(username)
        if doc is None:
            raise GiteaError("assignment user not found: " + username)
        if doc.get("is_admin") or self._int_id(doc, "user") != state["user_id"]:
            raise OwnershipError("gitea user %s does not match assignment state" % username)
        # Необратимый маркер начала отзыва — ДО первой мутации: после него create/повтор не
        # восстанавливает права и логин, даже если отзыв остался частичным.
        if state.get("phase") != "revoking":
            state["phase"] = "revoking"
            self._save_state(state, state_dir)
        if not self._deactivate_user(username):
            raise PartialRevokeError("assignment %s: gitea did not confirm deactivate (prohibit_login=true, "
                                     "active=false) for %s" % (assignment_id, username), result)
        result["blocked"] = True
        result["active"] = False
        user_path = "/api/v1/users/" + urllib.parse.quote(username, safe="")
        try:
            if self._basic is None:
                raise GiteaError("Basic admin credentials are not set: personal access tokens not deleted")
            for token in self._list_all(user_path + "/tokens", basic=True):
                self._request("DELETE", user_path + "/tokens/%d" % self._int_id(token, "token"), basic=True)
                result["tokens_deleted"] += 1
            if self._list_all(user_path + "/tokens", basic=True):
                raise GiteaError("gitea did not confirm the token list is empty")
            for key in self._list_all(user_path + "/keys"):
                self._request("DELETE", "/api/v1/admin/users/%s/keys/%d"
                              % (urllib.parse.quote(username, safe=""), self._int_id(key, "key")))
                result["keys_deleted"] += 1
            if self._list_all(user_path + "/keys"):
                raise GiteaError("gitea did not confirm the key list is empty")
        except GiteaError as exc:
            raise PartialRevokeError("assignment %s is blocked, but revoke is incomplete: %s"
                                     % (assignment_id, exc), result) from None
        # Все серверные шаги подтверждены read-back — только теперь отзыв завершён.
        # Это НЕ доказательство отзыва web cookie: см. cookie ниже.
        state["phase"] = "revoked"
        self._save_state(state, state_dir)
        result["cookie"] = COOKIE_UNVERIFIED
        return result

    def assignment_status(self, assignment_id, state_dir=None):
        """Состояние назначения без credentials: state, аккаунт, repo, доступ."""
        _validate_assignment(assignment_id)
        username = candidate_username(assignment_id)
        state = self._load_state(assignment_id, state_dir)
        status = {"assignment": assignment_id, "user": username, "state": None, "user_exists": False,
                  "owned": False, "blocked": None, "is_admin": None, "repo": None, "collaborator": None}
        if state is not None:
            status["state"] = state.get("phase")
            status["owned"] = state.get("user_id") is not None
        doc = self._get_user(username)
        if doc is None:
            status["repo"] = self.repo_status(assignment_id)
            return status
        status["user_exists"] = True
        status["is_admin"] = bool(doc.get("is_admin"))
        status["blocked"] = bool(doc.get("prohibit_login"))
        # `active` — строгий bool из read-back; всё остальное — неизвестно (None), не True.
        status["active"] = doc.get("active") if isinstance(doc.get("active"), bool) else None
        status["owned"] = status["owned"] and self._int_id(doc, "user") == state["user_id"]
        status["repo"] = self.repo_status(assignment_id)
        path = self._repo_path(assignment_id) + "/collaborators/" + urllib.parse.quote(username, safe="")
        try:
            perm = self._request("GET", path + "/permission")
        except GiteaError as exc:
            if exc.code != 404:
                raise
            perm = None
        if isinstance(perm, dict) and isinstance(perm.get("permission"), str):
            status["collaborator"] = perm["permission"]
        return status

    # ---- защищённый state назначения (вне git) ----

    def _state_path(self, assignment_id, state_dir):
        _validate_assignment(assignment_id)
        state_dir = state_dir or self.state_dir
        if not state_dir:
            raise ConfigError("GITEA_STATE_DIR is not set")
        return os.path.join(state_dir, assignment_id + ".json")

    @staticmethod
    def _check_secure_dir(directory, create=False):
        """Как secure_state_dir в e2e/stand/yc: итоговый каталог — наш владелец, не symlink, без прав
        group/other (700); права существующего каталога не меняются, небезопасный отвергается.
        Новые недостающие уровни создаются с 0700 (небезопасных новых родителей не бывает);
        существующие промежуточные уровни (/, /tmp, HOME) должны быть каталогами, не symlink."""
        if not directory or not os.path.isabs(directory):
            raise GiteaError("GITEA_STATE_DIR must be an absolute path")
        current = os.sep
        for part in directory.rstrip(os.sep).split(os.sep):
            if not part:
                continue
            current = os.path.join(current, part)
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                if not create:
                    raise GiteaError("assignment state directory is missing") from None
                try:
                    os.mkdir(current, 0o700)
                except OSError:
                    raise GiteaError("cannot create assignment state directory") from None
                continue
            except OSError:
                raise GiteaError("cannot inspect assignment state directory") from None
            if not stat.S_ISDIR(st.st_mode):
                raise GiteaError("assignment state directory path contains a non-directory or symlink")
        st = os.lstat(current)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise GiteaError("assignment state directory is not a secure directory owned by the current "
                             "user (expected mode 700); its permissions are not changed")
        return current

    def _load_state_doc(self, path):
        """Чтение защищённого JSON state: каталог 0700, файл 0600 нашего uid; иначе отказ
        без чтения. Отсутствующий каталог/файл — None."""
        try:
            self._check_secure_dir(os.path.dirname(path))
        except GiteaError as exc:
            # Отсутствующий каталог (create не выполнялся) — состояния нет; небезопасный — отказ.
            if exc.code is None and str(exc).endswith("is missing"):
                return None
            raise
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError:
            raise GiteaError("cannot inspect state file") from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise GiteaError("state file must be a regular file owned by the current user "
                             "with mode 600; nothing is read or changed")
        try:
            with open(path, "rb") as fh:
                data = fh.read(65536)
        except OSError:
            raise GiteaError("cannot read state file") from None
        try:
            state = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise GiteaError("state is malformed") from None
        if not isinstance(state, dict):
            raise GiteaError("state is malformed")
        return state

    def _load_state(self, assignment_id, state_dir=None):
        path = self._state_path(assignment_id, state_dir)
        state = self._load_state_doc(path)
        if state is not None and (not isinstance(state.get("password"), str)
                                  or not isinstance(state.get("template"), dict)):
            raise GiteaError("assignment state is malformed")
        return state

    def _save_state_doc(self, path, state):
        """Каталог 0700 (новый — создаётся, существующий — проверяется, права не меняются), файл 0600,
        атомарная замена; содержимое не печатается."""
        directory = self._check_secure_dir(os.path.dirname(path), create=True)
        try:
            try:
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
                    raise GiteaError("state file must be a regular file owned by the current "
                                     "user with mode 600; it is not overwritten")
            except FileNotFoundError:
                pass
            fd, tmp = tempfile.mkstemp(prefix=".state-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(json.dumps(state).encode("utf-8"))
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            raise GiteaError("cannot write state file") from None

    def _save_state(self, state, state_dir=None):
        self._save_state_doc(self._state_path(state["assignment"], state_dir), state)

    # ---- read-only deploy-доступ для git fetch (блок F) ----

    def _deploy_state_path(self, state_dir=None):
        state_dir = state_dir or self.state_dir
        if not state_dir:
            raise ConfigError("GITEA_STATE_DIR is not set")
        return os.path.join(state_dir, DEPLOY_STATE_DIR, DEPLOY_STATE_NAME)

    def _check_deploy_paths(self, token_file, state_dir=None):
        """Пути identity state и файла токена не пересекаются: иначе запись токена затирает state
        (или наоборот). Проверяется до любых API-мутаций и до записи."""
        identity = os.path.abspath(self._deploy_state_path(state_dir))
        identity_dir = os.path.dirname(identity)
        token = os.path.abspath(token_file)
        if token == identity_dir or token.startswith(identity_dir + os.sep):
            raise ConfigError("GITEA_DEPLOY_TOKEN_FILE must not point into the deploy identity state "
                              "directory %s" % DEPLOY_STATE_DIR)
        state_root = os.path.abspath(state_dir or self.state_dir)
        if os.path.dirname(token) == state_root and token.endswith(".json"):
            raise ConfigError("GITEA_DEPLOY_TOKEN_FILE must not be an assignment state file in "
                              "GITEA_STATE_DIR")

    def _load_deploy_state(self, state_dir=None):
        state = self._load_state_doc(self._deploy_state_path(state_dir))
        if state is None:
            return None
        if (not isinstance(state.get("user"), str) or not isinstance(state.get("password"), str)
                or not isinstance(state.get("token_name"), str)
                or not (state.get("user_id") is None or isinstance(state.get("user_id"), int))
                or not (state.get("token_id") is None or isinstance(state.get("token_id"), int))
                or not (state.get("token") is None or isinstance(state.get("token"), str))):
            raise GiteaError("deploy identity state is malformed")
        return state

    def _save_deploy_state(self, state, state_dir=None):
        self._save_state_doc(self._deploy_state_path(state_dir), state)

    @staticmethod
    def _check_token_value(token):
        """Токен fetch принимает только одну строку печатного ASCII (fetch_solution); иное — отказ,
        не запись и не печать."""
        if not isinstance(token, str) or not token or len(token) > DEPLOY_TOKEN_MAX_BYTES \
                or any(b < 0x21 or b > 0x7E for b in token.encode("utf-8")):
            raise GiteaError("gitea returned a token that is not a single printable line; refusing", code=409)
        return token

    @staticmethod
    def _check_token_scopes(doc):
        """Минимальный read-only scope по состоянию сервера: read:repository без all/write:*."""
        scopes = doc.get("scopes") if isinstance(doc, dict) else None
        if not isinstance(scopes, list) or DEPLOY_TOKEN_SCOPE not in scopes:
            raise GiteaError("gitea token scopes do not confirm read-only access", code=409)
        for scope in scopes:
            if not isinstance(scope, str) or scope == "all" or scope.startswith("write:"):
                raise GiteaError("gitea token has a non-read scope; refusing", code=409)

    def _read_deploy_token_file(self, path):
        """Существующий файл токена: обычный файл 0600 нашего uid, одна непустая строка; иначе отказ.
        Отсутствующий файл — None."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError:
            raise GiteaError("cannot inspect GITEA_DEPLOY_TOKEN_FILE") from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise GiteaError("GITEA_DEPLOY_TOKEN_FILE must be a regular file owned by the current user "
                             "with mode 600; nothing is read or changed")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            raise GiteaError("cannot read GITEA_DEPLOY_TOKEN_FILE") from None
        try:
            raw = os.read(fd, DEPLOY_TOKEN_MAX_BYTES + 1)
        except OSError:
            raise GiteaError("cannot read GITEA_DEPLOY_TOKEN_FILE") from None
        finally:
            os.close(fd)
        body = raw[:-1] if raw.endswith(b"\n") else raw
        if len(raw) > DEPLOY_TOKEN_MAX_BYTES or not body:
            raise GiteaError("GITEA_DEPLOY_TOKEN_FILE is empty or too large")
        return self._check_token_value(body.decode("ascii", "replace"))

    def _preflight_deploy_token_file(self, path):
        """Проверка цели ДО мутаций: существующий файл/каталог небезопасен — отказ."""
        self._read_deploy_token_file(path)
        try:
            self._check_secure_dir(os.path.dirname(path))
        except GiteaError as exc:
            if not (exc.code is None and str(exc).endswith("is missing")):
                raise

    def _write_deploy_token_file(self, path, token):
        """Атомарная запись токена: каталог 0700 (новый — создаётся), файл 0600; небезопасный
        существующий файл не перезаписывается."""
        self._check_token_value(token)
        directory = self._check_secure_dir(os.path.dirname(path), create=True)
        try:
            try:
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() \
                        or stat.S_IMODE(st.st_mode) != 0o600:
                    raise GiteaError("GITEA_DEPLOY_TOKEN_FILE must be a regular file owned by the current "
                                     "user with mode 600; it is not overwritten")
            except FileNotFoundError:
                pass
            fd, tmp = tempfile.mkstemp(prefix=".deploy-token-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write((token + "\n").encode("ascii"))
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            raise GiteaError("cannot write GITEA_DEPLOY_TOKEN_FILE") from None

    def _ensure_deploy_user(self, state, state_dir):
        """Не-admin пользователь GITEA_DEPLOY_USER: существующий используем только при доказанном
        владении (user_id в state или запланированный пароль), чужой аккаунт не усыновляется."""
        username = state["user"]
        doc = self._get_user(username)
        if doc is not None and state.get("user_id") is None:
            self._auth_uid = self._int_id(doc, "user")
            try:
                proven = self._password_is_ours(username, state["password"])
            finally:
                self._auth_uid = None
            if not proven:
                raise OwnershipError("gitea user %s exists but is not owned by the deploy identity state"
                                     % username)
            state["user_id"] = self._int_id(doc, "user")
            self._save_deploy_state(state, state_dir)
        elif doc is None and state.get("user_id") is not None:
            raise GiteaError("deploy identity state has user_id but gitea user %s is missing" % username,
                             code=409)
        if doc is None:
            self._request("POST", "/api/v1/admin/users", payload={
                "username": username,
                "email": username + "@deploy.invalid",
                "password": state["password"],
                "must_change_password": False,
                "visibility": "private",
                "restricted": False,
                "admin": False,
            })
            doc = self._get_user(username)
            if doc is None:
                raise GiteaError("gitea did not return deploy user %s after create" % username)
        if doc.get("is_admin"):
            raise GiteaError("gitea user %s is a site admin, refusing" % username, code=409)
        if doc.get("prohibit_login") or doc.get("active") is False:
            raise GiteaError("deploy user %s is blocked; refusing" % username, code=409)
        uid = self._int_id(doc, "user")
        if state.get("user_id") is None:
            state["user_id"] = uid
            self._save_deploy_state(state, state_dir)
        elif state["user_id"] != uid:
            raise OwnershipError("gitea user %s id mismatch: deploy identity state has another account"
                                 % username)

    def _refuse_org_membership(self, username):
        """Deploy-пользователь — collaborator ровно repo задания, не участник org (иначе доступ шире)."""
        path = "/api/v1/orgs/%s/members/%s" % (ORG, urllib.parse.quote(username, safe=""))
        try:
            self._request("GET", path)
        except GiteaError as exc:
            if exc.code != 404:
                raise
            return
        raise GiteaError("deploy user %s is a member of org %s; refusing broader access" % (username, ORG),
                         code=409)

    def _grant_read(self, assignment_id, username):
        """Только read collaborator ровно на repo задания (не org owner/member, не write), с read-back."""
        repo_path = self._repo_path(assignment_id)
        doc = self._request("GET", repo_path)
        if not isinstance(doc, dict) or doc.get("full_name") != ORG + "/" + assignment_id \
                or not doc.get("private"):
            raise GiteaError("assignment repo %s/%s is missing or not private"
                             % (ORG, assignment_id), code=409)
        path = repo_path + "/collaborators/" + urllib.parse.quote(username, safe="")
        self._request("PUT", path, payload={"permission": "read"})
        perm = self._request("GET", path + "/permission")
        if not isinstance(perm, dict) or perm.get("permission") != "read" \
                or perm.get("role_name") not in ("read", None):
            raise GiteaError("gitea did not confirm read-only collaborator access for %s" % username)
        return "read"

    def _ensure_deploy_token(self, state, token_file, state_dir):
        """Ровно один PAT deploy-пользователя: записанное значение переиспользуется и не теряется;
        утерянный/чужой токен — явная остановка, а не создание нового."""
        tokens = self._list_all(_user_path(state["user"]) + "/tokens", basic=True)
        by_id = {t.get("id"): t for t in tokens if isinstance(t, dict)}
        if state.get("token_id") is not None:
            recorded = by_id.get(state["token_id"])
            if recorded is None:
                raise GiteaError("deploy token recorded in the deploy identity state is missing on the "
                                 "gitea server; its value is not recoverable — recreate it explicitly",
                                 code=409)
            self._check_token_scopes(recorded)
            token = state.get("token")
            if not isinstance(token, str) or not token:
                raise GiteaError("deploy token value is not in the deploy identity state; refusing to "
                                 "create another token", code=409)
            current = self._read_deploy_token_file(token_file)
            if current is None:
                self._write_deploy_token_file(token_file, token)
            elif current != token:
                raise GiteaError("GITEA_DEPLOY_TOKEN_FILE does not contain the recorded deploy token; "
                                 "refusing to overwrite", code=409)
            return token, state["token_id"]
        unrecorded = [t for t in tokens if isinstance(t, dict) and t.get("name") == state["token_name"]]
        if unrecorded:
            raise GiteaError("gitea has an unrecorded deploy token named %s (a create response was lost); "
                             "delete it explicitly before repeating" % state["token_name"], code=409)
        doc = self._request("POST", _user_path(state["user"]) + "/tokens", basic=True,
                            payload={"name": state["token_name"], "scopes": [DEPLOY_TOKEN_SCOPE]})
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int) \
                or isinstance(doc.get("id"), bool) or not isinstance(doc.get("sha1"), str):
            raise GiteaError("gitea schema error: token response has no integer id/sha1")
        self._check_token_scopes(doc)
        token = self._check_token_value(doc["sha1"])
        # Checkpoint до записи файла: id и значение уже в state 0600, потеря записи файла — явная
        # остановка повтора, а не второй токен.
        state["token_id"] = doc["id"]
        state["token"] = token
        self._save_deploy_state(state, state_dir)
        self._write_deploy_token_file(token_file, token)
        return token, state["token_id"]

    def _confirm_read_only(self, assignment_id, token):
        """Read-back токеном deploy-пользователя: ветка main читается; создание ветки отказывается.
        Создание пробы возможно только при ошибочно выданных правах и сразу же убирается."""
        repo_path = self._repo_path(assignment_id)
        doc = self._request("GET", repo_path + "/branches/" + BRANCH, token=token)
        commit = doc.get("commit") if isinstance(doc, dict) else None
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not isinstance(sha, str):
            raise GiteaError("gitea schema error: deploy token read-back has no commit.id", code=409)
        _validate_sha(sha)
        probe = DEPLOY_BRANCH_PROBE_PREFIX + secrets.token_hex(8)
        try:
            self._request("POST", repo_path + "/branches", token=token,
                          payload={"new_branch_name": probe, "old_branch_name": BRANCH})
        except GiteaError as exc:
            if exc.code not in (403, 404):
                raise GiteaError("deploy token write probe failed: HTTP %s" % (exc.code,),
                                 code=exc.code) from None
            return exc.code
        cleanup_error = None
        try:
            self._request("DELETE", repo_path + "/branches/" + urllib.parse.quote(probe, safe=""))
        except GiteaError as exc:
            cleanup_error = exc
        message = ("deploy token can write to the assignment repo; read-only access is not confirmed")
        if cleanup_error is not None:
            reason = "HTTP %s" % (cleanup_error.code,) if cleanup_error.code else "no HTTP status"
            # Остаток пробы не скрывается: безопасное имя ветки даёт адресную уборку.
            message += "; probe branch %s was not deleted (%s) — delete it explicitly" % (probe, reason)
        raise GiteaError(message, code=409)

    def prepare_deploy_access(self, assignment_id, state_dir=None):
        """Read-only Git deploy identity: не-admin GITEA_DEPLOY_USER, collaborator read ровно на
        repo задания, один PAT read:repository в GITEA_DEPLOY_TOKEN_FILE 0600; read-back чтением
        main и отказом записи. Admin-токен для fetch не используется. Повтор идемпотентен;
        чужой/утерянный токен — явная остановка до мутации, без второго токена."""
        _validate_assignment(assignment_id)
        username = self.deploy_user
        if not isinstance(username, str) or not DEPLOY_USER_RE.fullmatch(username):
            raise ConfigError("GITEA_DEPLOY_USER must be a Gitea login [A-Za-z0-9._-], 1-40 chars")
        token_file = self.deploy_token_file
        if not token_file:
            raise ConfigError("GITEA_DEPLOY_TOKEN_FILE is not set")
        if not isinstance(token_file, str) or not os.path.isabs(token_file):
            raise ConfigError("GITEA_DEPLOY_TOKEN_FILE must be an absolute path")
        if self._basic is None:
            raise ConfigError("Basic admin credentials (GITEA_ADMIN_USERNAME/GITEA_ADMIN_PASSWORD) "
                              "are required to create the deploy token")
        self._check_deploy_paths(token_file, state_dir)
        self._preflight_deploy_token_file(token_file)
        state = self._load_deploy_state(state_dir)
        if state is None:
            state = {"user": username, "user_id": None, "password": secrets.token_urlsafe(32),
                     "token_id": None, "token_name": DEPLOY_TOKEN_NAME, "token": None,
                     "phase": "planned"}
            self._save_deploy_state(state, state_dir)
        elif state.get("user") != username:
            raise GiteaError("deploy identity state was created for another user; refusing", code=409)
        self._ensure_deploy_user(state, state_dir)
        self._refuse_org_membership(username)
        self._grant_read(assignment_id, username)
        token, token_id = self._ensure_deploy_token(state, token_file, state_dir)
        refused = self._confirm_read_only(assignment_id, token)
        state["phase"] = "ready"
        self._save_deploy_state(state, state_dir)
        return {
            "assignment": assignment_id,
            "user": username,
            "repo": ORG + "/" + assignment_id,
            "access": "read",
            "read": True,
            "write": False,
            "write_probe": refused,
            "token_id": token_id,
            "token": "saved to GITEA_DEPLOY_TOKEN_FILE (not printed)",
        }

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
                    "prepare-deploy, revoke, assignment-status.",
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
    p_create.add_argument("--entry-url", help="explicit HTTPS origin of the assignment")
    p_create.add_argument("--submission-url", help="installed persistent HTTPS /submission URL")
    p_create.add_argument("--template-dir", required=True, help="доверенный локальный каталог шаблона (без исполнения)")
    p_deploy = sub.add_parser("prepare-deploy",
                              help="read-only deploy-пользователь и PAT для git fetch repo задания")
    p_deploy.add_argument("assignment")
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
            options = {"entry_url": args.entry_url}
            if args.submission_url is not None:
                options["submission_url"] = args.submission_url
            _print_json(client.create_assignment(args.assignment, args.template_dir, **options), stdout)
        elif args.command == "prepare-deploy":
            _print_json(client.prepare_deploy_access(args.assignment), stdout)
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
