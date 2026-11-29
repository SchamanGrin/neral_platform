"""Токены сеанса сервиса и коды доступа (R16, R19).

Токен сеанса — непрозрачная строка `st_…` (Bearer к API), в базе — только её SHA-256 и права: выдаётся анониму
режима `public` или обменом кода. Код — `session` (одноразовый, ≤ 2 мин) или `link` (многоразовый, чтение одного
документа, пока документ жив и ссылка не отозвана). Отзыв ссылки и удаление документа удаляют токены каскадом.
"""

import hashlib
import re
import secrets
import time
import uuid
from datetime import datetime, timezone

from . import config, db
from .auth import MAX_TTL_S, Principal
from .db import Jsonb

TOKEN_PREFIX = "st_"
SESSION_CODE_TTL_S = 120
AUTHOR_SESSION_TTL_S = 8 * 3600         # сеанс страницы черновика автора (author-workspace R15)
ONE_TIME = ("session", "author")
PUBLIC_SUB = re.compile(r"pub_[A-Za-z0-9_-]{22,}")


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _at(ts: float | None) -> datetime | None:
    return datetime.fromtimestamp(ts, timezone.utc) if ts is not None else None


def iso(ts: float | None) -> str | None:
    return _at(ts).isoformat().replace("+00:00", "Z") if ts is not None else None


def issue_token(c, installation: str, kind: str, sub: str, roles: list, scope: dict, reports: list,
                exp: float, document_id: str | None = None, code_id: str | None = None) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.run(c, "INSERT INTO reports.session_token (token_hash, installation, kind, sub, roles, scope, reports, "
              "document_id, code_id, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
           _hash(token), installation, kind, sub, Jsonb(roles), Jsonb(scope), Jsonb(reports), document_id, code_id,
           _at(exp))
    return token


def verify_token(token: str) -> Principal | None:
    with db.pool().conn() as c:
        row = db.one(c, "SELECT *, extract(epoch FROM expires_at) AS exp FROM reports.session_token "
                        "WHERE token_hash = %s AND expires_at > now()", _hash(token))
    if row is None:
        return None
    return Principal(row["installation"], row["sub"], list(row["roles"]), dict(row["scope"]), list(row["reports"]),
                     row["kind"], int(row["exp"]), row["document_id"])


# --- режим public ---------------------------------------------------------------------------------------------

def public_token(inst_id: str, sub: str | None) -> dict:
    """Токен анонима: метка `sub` виджета принимается, если она своего вида, иначе — новая (R16)."""
    inst = config.installation(inst_id) if isinstance(inst_id, str) else None
    if inst is None or inst.mode != "public":
        return {}
    if not isinstance(sub, str) or not PUBLIC_SUB.fullmatch(sub):
        sub = "pub_" + secrets.token_urlsafe(24)
    roles = ["viewer", "editor"] if inst.demo else ["viewer"]
    exp = time.time() + MAX_TTL_S
    with db.pool().conn() as c:
        tok = issue_token(c, inst.id, "public", sub, roles, dict(inst.public_scope or {}), ["*"], exp)
    return {"token": tok, "sub": sub, "expires_at": iso(exp)}


# --- коды -----------------------------------------------------------------------------------------------------

def create_code(p: Principal, kind: str, document_id: str | None) -> dict:
    code = secrets.token_urlsafe(32)
    cid = "c_" + uuid.uuid4().hex
    now = time.time()
    expires = now + SESSION_CODE_TTL_S if kind in ONE_TIME else None
    token_exp = p.exp if p.kind in ("token", "session", "author") and p.exp else None
    with db.pool().conn() as c:
        db.run(c, "INSERT INTO reports.access_code (id, installation, kind, code_hash, document_id, sub, roles, scope, "
                  "reports, token_exp, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
               cid, p.installation, kind, _hash(code), document_id, p.sub,
               Jsonb(["viewer"] if kind == "link" else p.roles), Jsonb(p.scope), Jsonb(p.reports),
               _at(token_exp), _at(expires))
    return {"id": cid, "code": code, "kind": kind, "document_id": document_id, "expires_at": iso(expires)}


class CodeUsed(Exception):
    pass


def exchange(code: str) -> dict | None:
    """Обмен кода на токен сеанса; `session` — атомарно один раз. Неизвестный код — None, использованный — CodeUsed."""
    h = _hash(code)
    with db.pool().conn() as c:
        row = db.one(c, "SELECT *, extract(epoch FROM token_exp) AS texp FROM reports.access_code "
                        "WHERE code_hash = %s FOR UPDATE", h)
        if row is None or (row["expires_at"] and row["expires_at"] <= datetime.now(timezone.utc)):
            return None
        if row["kind"] in ONE_TIME:
            if row["used_at"] is not None:
                raise CodeUsed()
            db.run(c, "UPDATE reports.access_code SET used_at = now() WHERE id = %s", row["id"])
        exp = time.time() + (AUTHOR_SESSION_TTL_S if row["kind"] == "author" else MAX_TTL_S)
        if row["texp"] is not None:                          # сеанс не переживает токен, которым создан код
            exp = min(exp, float(row["texp"]))
        tok = issue_token(c, row["installation"], row["kind"], row["sub"], list(row["roles"]), dict(row["scope"]),
                          list(row["reports"]), exp, row["document_id"], row["id"])
    return {"token": tok, "expires_at": iso(exp), "document_id": row["document_id"]}


def revoke(p: Principal, code_id: str) -> bool:
    with db.pool().conn() as c:
        return db.run(c, "DELETE FROM reports.access_code WHERE id = %s AND installation = %s AND kind = 'link'",
                      code_id, p.installation) > 0
