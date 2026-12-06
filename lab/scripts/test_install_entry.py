"""Локальные тесты внешнего HTTPS-входа задания на `lab_ctl` (`install_entry.py`, #37 блок 2c).

Проверяется настоящий рендер доверенной конфигурации и установка юнитов на временной ФС с
подменённым только корнем (`prefix`): синтетические private state, assignment-state, ssh-ключ,
закреплённый known_hosts и TLS-файлы. Docker, SSH, systemd и сеть не запускаются.
"""

import base64
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import install_entry  # noqa: E402

ASSIGNMENT = "larch-01"
ENDPOINT = "203.0.113.42"
CONFIG_LOGICAL = "/var/lib/neral-lab/entry/%s/entry.json" % ASSIGNMENT
STATE_LOGICAL = "/var/lib/neral-lab/a3/%s.json" % ASSIGNMENT
KEY_LOGICAL = "/var/lib/neral-lab/ssh/%s" % ASSIGNMENT
KNOWN_HOSTS_LOGICAL = "/var/lib/neral-lab/ssh/known_hosts"
TLS_LOGICAL = "/var/lib/neral-lab/entry/%s/tls" % ASSIGNMENT
SSH_KEY_MATERIAL = "-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic-key-material\n"
TEST_DER = b"synthetic-certificate-der"
TEST_CERT = (b"-----BEGIN CERTIFICATE-----\n" + base64.b64encode(TEST_DER) + b"\n"
             b"-----END CERTIFICATE-----\n")
KNOWN_HOST_LINE = "%s ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticHostKeyMaterial\n" % ENDPOINT
SOURCE_ROOT = Path(__file__).resolve().parents[2]


class EntryFixture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="install-entry-")
        self.addCleanup(self._cleanup)
        self.uid = os.geteuid()
        self.gid = os.getegid()
        self.prefix = self.root
        self.mkdirs("/etc/systemd/system", 0o755)
        for logical in ("/var/lib/neral-lab", install_entry.ENTRY_ROOT,
                        "%s/%s" % (install_entry.ENTRY_ROOT, ASSIGNMENT), TLS_LOGICAL,
                        "/var/lib/neral-lab/a3", "/var/lib/neral-lab/ssh"):
            self.mkdirs(logical, 0o700)
        self.write_private(CONFIG_LOGICAL, self.config_document())
        self.write_private(STATE_LOGICAL, {"assignment_id": ASSIGNMENT, "status": "ready",
                                           "vm_id": "epd-synthetic", "public_ip": ENDPOINT})
        self.write_private(KEY_LOGICAL, SSH_KEY_MATERIAL.encode())
        self.write_private(KNOWN_HOSTS_LOGICAL, KNOWN_HOST_LINE.encode())
        self.write_private("%s/%s" % (TLS_LOGICAL, install_entry.TLS_KEY),
                           b"-----BEGIN PRIVATE KEY-----\nsynthetic\n")
        self.write_file("%s/%s" % (TLS_LOGICAL, install_entry.TLS_CERT), TEST_CERT, 0o644)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)

    def dest(self, absolute):
        return os.path.join(self.root, absolute.lstrip("/"))

    def config_document(self, **overrides):
        document = {
            "assignment_id": ASSIGNMENT,
            "entry_port": 8443,
            "assignment_state": STATE_LOGICAL,
            "ssh_key": KEY_LOGICAL,
            "known_hosts": KNOWN_HOSTS_LOGICAL,
        }
        document.update(overrides)
        return document

    def write_private(self, logical, value):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
        self.write_file(logical, raw, 0o600)


    def mkdirs(self, logical, mode):
        path = self.dest(logical)
        os.makedirs(path, exist_ok=True)
        os.chmod(path, mode)

    def write_file(self, logical, raw, mode):
        path = self.dest(logical)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(raw)
        os.chmod(path, mode)
        return path

    def install(self, config_logical=CONFIG_LOGICAL):
        return install_entry.install(config_logical, str(SOURCE_ROOT), prefix=self.prefix,
                                     service_uid=self.uid, service_gid=self.gid)

    def rendered(self, name):
        with open(self.dest("%s/%s" % (install_entry.ENTRY_ROOT + "/" + ASSIGNMENT, name)),
                  "r", encoding="utf-8") as handle:
            return handle.read()

    def refusal(self, function, *args, **kwargs):
        with self.assertRaises(install_entry.EntryError) as raised:
            function(*args, **kwargs)
        return str(raised.exception)


class TunnelConfigTest(EntryFixture):
    def test_loopback_forward_with_pinned_host_key_and_no_agent(self):
        result = self.install()
        self.assertEqual(result["status"], "installed")
        text = self.rendered("ssh_config")
        self.assertIn("HostName %s" % ENDPOINT, text)
        self.assertIn("User ubuntu", text)
        self.assertIn("IdentityFile %s" % KEY_LOGICAL, text)
        self.assertIn("StrictHostKeyChecking yes", text)
        self.assertIn("UserKnownHostsFile %s" % KNOWN_HOSTS_LOGICAL, text)
        self.assertIn("GlobalKnownHostsFile /dev/null", text)
        self.assertIn("UpdateHostKeys no", text)
        self.assertIn("IdentitiesOnly yes", text)
        self.assertIn("BatchMode yes", text)
        self.assertIn("ForwardAgent no", text)
        self.assertIn("PermitLocalCommand no", text)
        self.assertIn("ExitOnForwardFailure yes", text)
        self.assertIn("LocalForward 127.0.0.1:18443 127.0.0.1:8080", text)
        for unsafe in ("0.0.0.0", "*:", "GatewayPorts", "DynamicForward", "RemoteForward",
                       "synthetic-key-material"):
            self.assertNotIn(unsafe, text)
        self.assertNotIn("PermitLocalCommand yes", text)

    def test_config_is_rendered_only_in_private_state(self):
        result = self.install()
        for name in ("ssh_config", "Caddyfile"):
            path = self.dest("%s/%s/%s" % (install_entry.ENTRY_ROOT, ASSIGNMENT, name))
            info = os.lstat(path)
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600, name)
            self.assertEqual(info.st_uid, self.uid, name)
        self.assertEqual(len(result["rendered"]), 2)


class CaddyfileTest(EntryFixture):
    def test_tls_on_assignment_port_proxies_to_tunnel_without_second_auth(self):
        self.install()
        text = self.rendered("Caddyfile")
        self.assertIn("admin off", text)
        self.assertIn("auto_https off", text)
        self.assertIn(":8443 {", text)
        self.assertIn("tls /etc/caddy/tls/cert.pem /etc/caddy/tls/key.pem", text)
        self.assertIn("reverse_proxy 127.0.0.1:18443 {", text)
        self.assertIn("header_up X-Forwarded-Proto https", text)
        self.assertNotIn("basic_auth", text)
        self.assertNotIn("0.0.0.0", text)

    def test_entry_url_and_certificate_fingerprint_are_public_values(self):
        result = self.install()
        self.assertEqual(result["entry_url"], "https://%s:8443/" % ENDPOINT)
        self.assertEqual(result["certificate"], "sha256:%s" % hashlib.sha256(TEST_DER).hexdigest())
        dumped = json.dumps(result)
        self.assertNotIn("synthetic-key-material", dumped)
        self.assertNotIn("PRIVATE KEY", dumped)


class UnitsTest(EntryFixture):
    def test_units_installed_with_fixed_paths_and_pinned_caddy_image(self):
        result = self.install()
        tunnel = Path(self.dest("/etc/systemd/system/%s" % install_entry.TUNNEL_UNIT)).read_text()
        entry = Path(self.dest("/etc/systemd/system/%s" % install_entry.ENTRY_UNIT)).read_text()
        self.assertEqual(sorted(result["units_changed"]), sorted(result["units"]))
        self.assertIn("User=lab", tunnel)
        self.assertIn("ExecStart=/usr/bin/ssh -F /var/lib/neral-lab/entry/%i/ssh_config "
                      "-N lab-tunnel", tunnel)
        self.assertIn("Restart=always", tunnel)
        self.assertNotIn("sudo", tunnel)
        self.assertIn("User=lab", entry)
        self.assertIn("--network host", entry)
        self.assertIn("-v /var/lib/neral-lab/entry/%i/Caddyfile:/etc/caddy/Caddyfile:ro", entry)
        self.assertIn("-v /var/lib/neral-lab/entry/%i/tls:/etc/caddy/tls:ro", entry)
        self.assertIn("${LAB_ENTRY_CADDY_IMAGE} caddy run --config /etc/caddy/Caddyfile", entry)
        self.assertNotIn("sh -c", entry)
        image = entry.split("Environment=LAB_ENTRY_CADDY_IMAGE=", 1)[1].splitlines()[0]
        env_example = (SOURCE_ROOT / "lab/runtime/.env.example").read_text(encoding="utf-8")
        pinned = [line.split("=", 1)[1] for line in env_example.splitlines()
                  if line.startswith("CADDY_IMAGE=")][0]
        self.assertEqual(image, pinned, "образ входа должен совпадать с тегом runtime ВМ задания")

    def test_repeat_install_keeps_units_unchanged(self):
        self.install()
        second = self.install()
        self.assertEqual(second["units_changed"], [])


class RefusalTest(EntryFixture):
    def test_port_outside_lab_ctl_firewall_range_is_refused(self):
        for port in (443, 8080, 8453):
            self.write_private(CONFIG_LOGICAL, self.config_document(entry_port=port))
            self.assertIn("вне диапазона", self.refusal(self.install))

    def test_unpinned_host_key_is_refused_before_any_render(self):
        self.write_private(KNOWN_HOSTS_LOGICAL, b"198.51.100.7 ssh-ed25519 AAAAsynthetic\n")
        self.assertIn("host key", self.refusal(self.install))
        self.assertFalse(os.path.exists(self.dest("%s/%s/ssh_config"
                                                  % (install_entry.ENTRY_ROOT, ASSIGNMENT))))

    def test_tls_key_must_be_private(self):
        os.chmod(self.dest("%s/%s" % (TLS_LOGICAL, install_entry.TLS_KEY)), 0o644)
        self.assertIn("0600", self.refusal(self.install))

    def test_missing_tls_certificate_is_refused(self):
        os.unlink(self.dest("%s/%s" % (TLS_LOGICAL, install_entry.TLS_CERT)))
        self.assertIn("сертификат TLS", self.refusal(self.install))

    def test_config_is_allowlisted_private_and_complete(self):
        self.write_private(CONFIG_LOGICAL, self.config_document(extra="/tmp/anything"))
        self.assertIn("не соответствует формату", self.refusal(self.install))
        self.write_private(CONFIG_LOGICAL, self.config_document())
        os.chmod(self.dest(CONFIG_LOGICAL), 0o644)
        self.assertIn("0600", self.refusal(self.install))

    def test_state_owner_is_service_user_not_installer_uid(self):
        # На lab_ctl установщик идёт от root, а state принадлежит lab: проверка владельца должна
        # опираться на service_uid, иначе установка либо откажет, либо примет чужой файл.
        message = self.refusal(install_entry.install, CONFIG_LOGICAL, str(SOURCE_ROOT),
                               prefix=self.prefix, service_uid=self.uid + 1,
                               service_gid=self.gid)
        self.assertIn("принадлежать пользователю %s" % install_entry.SERVICE_USER, message)

    def test_start_requires_real_systemd(self):
        self.install()
        self.assertIn("только для настоящего systemd", self.refusal(
            install_entry.start, CONFIG_LOGICAL, prefix=self.prefix, service_uid=self.uid))


class CliTest(EntryFixture):
    def test_cli_requires_root_for_real_install(self):
        if os.geteuid() == 0:
            self.skipTest("тест проверяет отказ непривилегированного запуска")
        stderr = io.StringIO()
        with mock.patch.object(install_entry.sys, "stderr", stderr):
            code = install_entry.main(["install", "--config", CONFIG_LOGICAL])
        self.assertEqual(code, 2)
        self.assertIn("от root", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
