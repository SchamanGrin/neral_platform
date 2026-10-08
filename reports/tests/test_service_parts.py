"""Модульные тесты сервиса: проверка токена встраивания (R15), ключ инсталляции (R18), мигратор (R14), артефакт (R5)."""

import base64
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

try:
    from neral_reports_service import artifacts, auth, migrate
except ImportError as e:                                    # окружение без пакетов сервиса (make venv)
    raise unittest.SkipTest(f"пакеты сервиса не установлены: {e}") from None


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Token(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.key = Ed25519PrivateKey.generate()
        pub = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        inst = {"id": "inst", "mode": "signed", "keys": {"k1": {"ed25519_public": base64.b64encode(pub).decode()}},
                "server_keys": {"ci": {"sha256_env": "T_KEY_SHA", "roles": ["viewer", "nobody"]}}}
        Path(self.tmp.name, "inst.yaml").write_text(json.dumps(inst), encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"REPORTS_CONFIG_DIR": self.tmp.name,
                                                "T_KEY_SHA": hashlib.sha256(b"secret-key").hexdigest()})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def token(self, header=None, **over):
        now = int(time.time())
        claims = {"installation": "inst", "sub": "u1", "roles": ["viewer", "root"], "scope": {"t": "1"},
                  "reports": ["*"], "aud": "reports", "iat": now, "exp": now + 600, **over}
        h = header or {"alg": "Ed25519", "kid": "k1", "typ": "JWT"}
        si = f"{b64u(json.dumps(h).encode())}.{b64u(json.dumps(claims).encode())}"
        return f"{si}.{b64u(self.key.sign(si.encode()))}"

    def test_valid_and_unknown_roles_dropped(self):
        p = auth.verify_jws(self.token())
        self.assertEqual((p.installation, p.sub, p.roles, p.scope), ("inst", "u1", ["viewer"], {"t": "1"}))
        self.assertEqual(auth.verify_jws(self.token({"alg": "EdDSA", "kid": "k1"})).sub, "u1")

    def test_rejected(self):
        now = int(time.time())
        bad = [self.token({"alg": "none", "kid": "k1"}), self.token({"alg": "HS256", "kid": "k1"}),
               self.token({"alg": "Ed25519", "kid": "k2"}), self.token(exp=now - 120),
               self.token(aud="other"), self.token(exp=now + 3600), self.token(nbf=now + 300),
               self.token(installation="nope"), self.token()[:-4] + "AAAA", "a.b"]
        for t in bad:
            with self.assertRaises(auth.Unauthenticated, msg=t[:40]):
                auth.verify_jws(t)

    def test_leeway(self):
        now = int(time.time())
        self.assertEqual(auth.verify_jws(self.token(exp=now - 30, iat=now - 600)).sub, "u1")

    def test_server_key(self):
        p = auth.authenticate("Bearer secret-key")
        self.assertEqual((p.kind, p.installation, p.roles), ("server", "inst", ["viewer"]))
        with self.assertRaises(auth.Unauthenticated):
            auth.authenticate("Bearer wrong")
        with self.assertRaises(auth.Unauthenticated):
            auth.authenticate(None)


class Migrations(unittest.TestCase):
    def test_load_order_and_hash(self):
        ms = migrate.load()
        self.assertTrue(ms and ms[0].version == "0001")
        self.assertEqual([m.version for m in ms], sorted(m.version for m in ms))

    def test_non_transactional_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "0001_x.sql").write_text("CREATE INDEX CONCURRENTLY i ON t (a);", encoding="utf-8")
            with self.assertRaises(migrate.MigrateError):
                migrate.load(Path(d))
            Path(d, "0001_x.sql").write_text("-- CONCURRENTLY в комментарии\nSELECT 1;", encoding="utf-8")
            self.assertEqual(len(migrate.load(Path(d))), 1)


class Artifact(unittest.TestCase):
    def test_files_skip_hidden_and_cache(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "report.yaml").write_text("id: x\n", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "a.pyc").write_bytes(b"x")
            (root / ".git").mkdir()
            (root / ".git" / "HEAD").write_text("ref", encoding="utf-8")
            self.assertEqual(list(artifacts.read_files(root)), ["report.yaml"])


if __name__ == "__main__":
    unittest.main()


class Embed(unittest.TestCase):
    """М2: параметры по умолчанию (R6), метка анонима (R16), CORS (R24)."""

    def test_default_params_only_declared(self):
        from neral_reports_service.api import default_params
        schema = {"properties": {"a": {"type": "string", "default": "x"}, "b": {"type": "string"},
                                 "c": {"type": "object", "default": {"k": 1}}}}
        got = default_params(schema)
        self.assertEqual(got, {"a": "x", "c": {"k": 1}})
        got["c"]["k"] = 2                                       # копия, схема пакета не меняется
        self.assertEqual(schema["properties"]["c"]["default"], {"k": 1})
        self.assertEqual(default_params({}), {})

    def test_public_sub_shape(self):
        from neral_reports_service.access import PUBLIC_SUB
        self.assertTrue(PUBLIC_SUB.fullmatch("pub_" + "A" * 22))
        for bad in ("pub_short", "user-1", "pub_" + "A" * 21, "pub_" + "a" * 22 + "!"):
            self.assertIsNone(PUBLIC_SUB.fullmatch(bad), bad)

    def test_cors_origin_from_installations(self):
        from neral_reports_service import web
        with tempfile.TemporaryDirectory() as d:
            for i, origins in (("a", ["https://a.test"]), ("b", ["https://b.test", "https://a.test"])):
                Path(d, f"{i}.yaml").write_text(json.dumps({"id": i, "origins": origins}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"REPORTS_CONFIG_DIR": d}):
                self.assertTrue(web.origin_allowed("https://b.test"))
                self.assertFalse(web.origin_allowed("https://evil.test"))
                self.assertEqual(web.all_origins(), ["https://a.test", "https://b.test"])
