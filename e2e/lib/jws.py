"""Токен встраивания для тестов: JWS compact с подписью Ed25519 — через `openssl` (OpenSSL ≥ 3), без библиотек.

Тест выпускает ключ, кладёт открытую часть в конфиг инсталляции и подписывает любые заголовок и claims — в том
числе намеренно неверные (`alg: none`, `HS256`, чужой `kid`), чтобы проверить отказ сервиса.
"""

import base64
import hashlib
import hmac
import json
import subprocess
import tempfile
import time
from pathlib import Path


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _openssl(*args: str, input: bytes | None = None) -> bytes:
    r = subprocess.run(["openssl", *args], input=input, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)}: {r.stderr.decode(errors='replace')}")
    return r.stdout


class Ed25519Key:
    """Закрытый ключ во временном файле; `public_b64` — 32 байта открытого ключа в base64 (как в конфиге)."""

    def __init__(self, kid: str):
        self.kid = kid
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "key.pem"
        _openssl("genpkey", "-algorithm", "ed25519", "-out", str(self.path))
        der = _openssl("pkey", "-in", str(self.path), "-pubout", "-outform", "DER")
        self.public_raw = der[-32:]                 # SubjectPublicKeyInfo Ed25519: 12 байт префикса + 32 байта ключа
        self.public_b64 = base64.b64encode(self.public_raw).decode()

    def sign(self, data: bytes) -> bytes:
        with tempfile.NamedTemporaryFile() as f:
            f.write(data)
            f.flush()
            return _openssl("pkeyutl", "-sign", "-inkey", str(self.path), "-rawin", "-in", f.name)


def encode(header: dict, claims: dict, signer=None, signature: bytes | None = None) -> str:
    """Собрать JWS; `signer` — функция байты → подпись; `signature` — готовая подпись (для подделок)."""
    head = b64url(json.dumps(header, separators=(",", ":")).encode())
    body = b64url(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
    signing_input = f"{head}.{body}".encode()
    if signature is None:
        signature = signer(signing_input) if signer else b""
    return f"{head}.{body}.{b64url(signature)}"


def claims(installation: str, sub: str = "user-1", roles=("viewer",), scope: dict | None = None,
           reports=("*",), ttl: int = 600, aud: str = "reports", **extra) -> dict:
    now = int(time.time())
    c = {"installation": installation, "sub": sub, "roles": list(roles), "scope": scope or {},
         "reports": list(reports), "aud": aud, "iat": now, "exp": now + ttl}
    c.update(extra)
    return c


def token(key: Ed25519Key, claims_: dict, alg: str = "Ed25519", kid: str | None = None) -> str:
    return encode({"alg": alg, "kid": kid or key.kid, "typ": "JWT"}, claims_, key.sign)


def hs256(secret: bytes, claims_: dict, kid: str) -> str:
    """Подделка: тот же заголовок, но HMAC (атака подмены алгоритма — секретом служит открытый ключ)."""
    return encode({"alg": "HS256", "kid": kid, "typ": "JWT"}, claims_,
                  lambda b: hmac.new(secret, b, hashlib.sha256).digest())
