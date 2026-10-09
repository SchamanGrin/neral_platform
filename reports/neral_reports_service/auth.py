"""Личность запроса (R15, R18): токен встраивания (JWS compact, Ed25519) или ключ инсталляции «сервер — сервер».

Проверка JWS — своя, без библиотеки JWT: алгоритм фиксирован (`Ed25519` или устаревший синоним `EdDSA`, RFC 9864),
ключ — только по `kid` из конфига инсталляции, без JWK и HMAC; claims проверяются с допуском часов 60 с.
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import config

ALGS = ("Ed25519", "EdDSA")
AUDIENCE = "reports"
LEEWAY_S = 60
MAX_TTL_S = 15 * 60


class Unauthenticated(Exception):
    """401 — причина только для журнала, наружу не уходит."""


@dataclass
class Principal:
    installation: str
    sub: str
    roles: list
    scope: dict = field(default_factory=dict)
    reports: list = field(default_factory=lambda: ["*"])
    kind: str = "token"                 # token | server | public | session | link
    exp: int | None = None
    document_id: str | None = None      # токен по ссылке — только этот документ (R19)

    def has(self, role: str) -> bool:
        return role in self.roles

    def may_report(self, report_id: str) -> bool:
        return "*" in self.reports or report_id in self.reports


def _b64url(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (binascii.Error, ValueError):
        raise Unauthenticated("base64url") from None


def verify_jws(token: str, now: float | None = None) -> Principal:
    parts = token.split(".")
    if len(parts) != 3:
        raise Unauthenticated("не JWS compact")
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
    except ValueError:
        raise Unauthenticated("заголовок или claims — не JSON") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise Unauthenticated("заголовок или claims — не объект")
    if header.get("alg") not in ALGS:
        raise Unauthenticated(f"alg {header.get('alg')!r} не принимается")
    if set(header) - {"alg", "kid", "typ"}:
        raise Unauthenticated("лишние поля заголовка")
    inst_id = claims.get("installation")
    inst = config.installation(inst_id) if isinstance(inst_id, str) else None
    if inst is None:
        raise Unauthenticated("инсталляция неизвестна")
    key = (inst.keys or {}).get(header.get("kid")) if isinstance(header.get("kid"), str) else None
    if not key or not key.get("ed25519_public"):
        raise Unauthenticated("kid неизвестен")
    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(key["ed25519_public"]))
        pub.verify(_b64url(parts[2]), f"{parts[0]}.{parts[1]}".encode("ascii"))
    except (InvalidSignature, ValueError, binascii.Error, UnicodeEncodeError):
        raise Unauthenticated("подпись неверна") from None
    now = time.time() if now is None else now
    exp, iat, nbf = claims.get("exp"), claims.get("iat"), claims.get("nbf")
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (exp, iat)):
        raise Unauthenticated("нет exp или iat")
    if nbf is not None and (not isinstance(nbf, (int, float)) or nbf > now + LEEWAY_S):
        raise Unauthenticated("nbf в будущем")
    if exp < now - LEEWAY_S:
        raise Unauthenticated("срок истёк")
    if iat > now + LEEWAY_S:
        raise Unauthenticated("iat в будущем")
    if exp - iat > MAX_TTL_S:
        raise Unauthenticated("срок токена больше 15 минут")
    aud = claims.get("aud")
    if aud != AUDIENCE and not (isinstance(aud, list) and AUDIENCE in aud):
        raise Unauthenticated("aud чужой")
    sub, roles = claims.get("sub"), claims.get("roles")
    if not isinstance(sub, str) or not sub or not isinstance(roles, list):
        raise Unauthenticated("нет sub или roles")
    scope = claims.get("scope") or {}
    reports = claims.get("reports") if claims.get("reports") is not None else ["*"]
    if not isinstance(scope, dict) or not isinstance(reports, list):
        raise Unauthenticated("scope или reports неверного вида")
    roles = [r for r in roles if r in config.ROLES]
    if inst.mode == "public":
        roles = [r for r in roles if r == "viewer" or (r == "editor" and inst.demo)]
    return Principal(inst.id, sub, roles, scope, reports, "token", int(exp))


def verify_server_key(key: str) -> Principal | None:
    """Ключ инсталляции: SHA-256 ключа сравнивается с `server_keys.<имя>.sha256_env` каждой инсталляции."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    for inst in config.installations():
        for name, sk in (inst.server_keys or {}).items():
            want = os.environ.get(sk.get("sha256_env") or "", "").strip().lower()
            if want and hmac.compare_digest(want, digest):
                roles = [r for r in sk.get("roles") or [] if r in config.ROLES]
                return Principal(inst.id, f"server:{name}", roles, dict(sk.get("scope") or {}), ["*"], "server")
    return None


def authenticate(header: str | None) -> Principal:
    if not header or not header.startswith("Bearer "):
        raise Unauthenticated("нет Bearer")
    cred = header[7:].strip()
    if cred.startswith("st_"):
        from . import access
        p = access.verify_token(cred)
        if p is None:
            raise Unauthenticated("токен сеанса неизвестен, истёк или отозван")
        return p
    if cred.count(".") == 2:
        return verify_jws(cred)
    p = verify_server_key(cred)
    if p is None:
        raise Unauthenticated("ключ неизвестен")
    return p
