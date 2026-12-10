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
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import install_entry  # noqa: E402

ASSIGNMENT = "larch-01"
# Адрес ВМ задания (гость) и публичный host `lab_ctl` — разные значения: ссылка входа и SAN
# сертификата строятся от controller host, а гостевой адрес идёт только в HostName туннеля.
ENDPOINT = "203.0.113.42"
CONTROLLER_HOST = "lab-ctl.example.test"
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
            "entry_host": CONTROLLER_HOST,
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

    def test_review_tunnel_reuses_pinned_policy_with_new_address_under_old_pin(self):
        # Операторский туннель просмотра (#49): адрес ВМ после resume новый, а host key закреплён за
        # прежним адресом — ssh сверяет ключ по HostKeyAlias; forward только loopback на порт просмотра.
        config = install_entry.EntryConfig(self.config_document())
        text = install_entry.render_ssh_config(
            config, "198.51.100.9", listen_port=18080, host_alias="lab-review",
            host_key_alias=ENDPOINT)
        self.assertIn("Host lab-review", text)
        self.assertNotIn("Host lab-tunnel", text)
        self.assertIn("HostName 198.51.100.9", text)
        self.assertIn("HostKeyAlias %s" % ENDPOINT, text)
        self.assertIn("LocalForward 127.0.0.1:18080 127.0.0.1:8080", text)
        self.assertNotIn("18443", text)
        for required in ("IdentityFile %s" % KEY_LOGICAL, "StrictHostKeyChecking yes",
                         "UserKnownHostsFile %s" % KNOWN_HOSTS_LOGICAL,
                         "GlobalKnownHostsFile /dev/null", "UpdateHostKeys no", "BatchMode yes",
                         "IdentitiesOnly yes", "ForwardAgent no", "ForwardX11 no",
                         "PermitLocalCommand no", "ProxyCommand none", "ExitOnForwardFailure yes",
                         "ControlMaster no", "ControlPath none"):
            self.assertIn(required, text)
        for unsafe in ("0.0.0.0", "*:", "GatewayPorts", "DynamicForward", "RemoteForward",
                       "StrictHostKeyChecking no", "StrictHostKeyChecking accept-new",
                       "synthetic-key-material", "UserKnownHostsFile /dev/null"):
            self.assertNotIn(unsafe, text)
        # По умолчанию — прежний туннель кандидатского входа, без HostKeyAlias (поведение не меняется).
        self.assertNotIn("HostKeyAlias", install_entry.render_ssh_config(config, ENDPOINT))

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
        self.assertEqual(result["entry_url"], "https://%s:8443/" % CONTROLLER_HOST)
        self.assertEqual(result["certificate"], "sha256:%s" % hashlib.sha256(TEST_DER).hexdigest())
        dumped = json.dumps(result)
        self.assertNotIn("synthetic-key-material", dumped)
        self.assertNotIn("PRIVATE KEY", dumped)

    def test_entry_url_uses_controller_host_and_tunnel_keeps_guest_endpoint(self):
        result = self.install()
        # Ссылка входа — публичный host lab_ctl, а не адрес гостевой ВМ: сервис слушает на lab_ctl,
        # ссылка на гостя неработоспособна и раскрывает его адрес.
        self.assertEqual(result["entry_url"], "https://%s:8443/" % CONTROLLER_HOST)
        self.assertNotIn(ENDPOINT, result["entry_url"])
        self.assertIn("HostName %s" % ENDPOINT, self.rendered("ssh_config"))
        self.assertNotIn("HostName %s" % CONTROLLER_HOST, self.rendered("ssh_config"))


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

    def test_ipv4_controller_host_is_accepted(self):
        self.write_private(CONFIG_LOGICAL, self.config_document(entry_host="198.51.100.10"))
        self.assertEqual(self.install()["entry_url"], "https://198.51.100.10:8443/")

    def test_controller_host_must_be_host_without_scheme_port_or_credentials(self):
        for bad in ("https://lab-ctl.example.test", "lab-ctl.example.test:8443",
                    "lab-ctl.example.test/entry", "user:pass@lab-ctl.example.test", "lab ctl",
                    "-lab.example.test", "lab..example.test", "198.51.100.300", ""):
            self.write_private(CONFIG_LOGICAL, self.config_document(entry_host=bad))
            self.assertIn("публичный host входа", self.refusal(self.install), bad)

    def test_controller_host_must_not_repeat_the_guest_endpoint(self):
        # Ровно исходный дефект: в entry_host попадает адрес ВМ задания — установка обязана отказать.
        self.write_private(CONFIG_LOGICAL, self.config_document(entry_host=ENDPOINT))
        self.assertIn("совпадает с адресом ВМ задания", self.refusal(self.install))
        self.assertFalse(os.path.exists(self.dest("%s/%s/ssh_config"
                                                  % (install_entry.ENTRY_ROOT, ASSIGNMENT))))

    def test_start_requires_real_systemd(self):
        self.install()
        self.assertIn("только для настоящего systemd", self.refusal(
            install_entry.start, CONFIG_LOGICAL, prefix=self.prefix, service_uid=self.uid))


class StartUnitsTest(EntryFixture):
    """Запуск юнитов перечитывает конфигурацию systemd: без `daemon-reload` только что записанные
    unit-файлы не видны, и `enable --now` сработает по старому описанию (или откажет).

    `subprocess.run` подменён: настоящий systemd/Docker не запускаются.
    """

    def config(self):
        return install_entry.load_entry_config(self.dest(CONFIG_LOGICAL), self.uid)

    def test_daemon_reload_runs_before_enable_and_start(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with mock.patch.object(install_entry.subprocess, "run", fake_run):
            result = install_entry.start_units(self.config())
        self.assertEqual(result, {"status": "started", "assignment_id": ASSIGNMENT})
        self.assertEqual(calls, [
            [install_entry.SYSTEMCTL, "daemon-reload"],
            [install_entry.SYSTEMCTL, "enable", "--now",
             "neral-lab-tunnel@%s.service" % ASSIGNMENT,
             "neral-lab-entry@%s.service" % ASSIGNMENT],
        ])

    def test_failed_daemon_reload_stops_before_enable(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 1, b"", b"secret stderr text")

        with mock.patch.object(install_entry.subprocess, "run", fake_run):
            with self.assertRaises(install_entry.EntryError) as raised:
                install_entry.start_units(self.config())
        message = str(raised.exception)
        self.assertIn("daemon-reload", message)
        self.assertIn("с кодом 1", message)
        self.assertNotIn("secret stderr", message, "сырой stderr systemctl на верхнем уровне не показываем")
        self.assertEqual(len(calls), 1, "после отказа daemon-reload юниты не запускаются")

    def test_missing_systemctl_is_reported_without_traceback(self):
        with mock.patch.object(install_entry.subprocess, "run", side_effect=OSError("no systemctl")):
            self.assertIn("не выполнен", self.refusal(install_entry.start_units, self.config()))


class StopUnitsTest(EntryFixture):
    """Закрытие входа: root — напрямую, пользователь платформы — только `sudo -n` на точный argv."""

    def setUp(self):
        super().setUp()
        self.mkdirs("/etc/sudoers.d", 0o755)
        # stop читает конфигурацию входа как service_uid; в тесте uid текущий
        self.entry_config = install_entry.load_entry_config(self.dest(CONFIG_LOGICAL), self.uid)

    def test_stop_via_sudo_uses_exact_unit_names_without_wildcard(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with mock.patch.object(install_entry.subprocess, "run", fake_run):
            result = install_entry.stop_units(self.entry_config, via_sudo=True)
        self.assertEqual(result, {"status": "stopped", "assignment_id": ASSIGNMENT})
        self.assertEqual(calls, [[install_entry.SUDO, "-n", install_entry.SYSTEMCTL, "stop",
                                  "neral-lab-tunnel@%s.service" % ASSIGNMENT,
                                  "neral-lab-entry@%s.service" % ASSIGNMENT]])
        line = install_entry.stop_sudoers_line(ASSIGNMENT)
        self.assertNotIn("@*", line)
        self.assertNotIn("disable", line)
        self.assertNotIn("restart", line)
        self.assertIn("stop neral-lab-tunnel@larch-01.service neral-lab-entry@larch-01.service", line)

    def test_stop_as_root_is_direct(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with mock.patch.object(install_entry.subprocess, "run", fake_run):
            install_entry.stop_units(self.entry_config, via_sudo=False)
        self.assertEqual(calls[0][:2], [install_entry.SYSTEMCTL, "stop"])
        self.assertNotIn(install_entry.SUDO, calls[0])

    def test_stop_refused_by_sudo_is_not_success(self):
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, b"", b"denied")):
            message = self.refusal(install_entry.stop_units, self.entry_config, via_sudo=True)
        self.assertIn("кодом 1", message)
        self.assertNotIn("denied", message)

    def test_stop_refuses_foreign_assignment_without_stopping_units(self):
        with mock.patch.object(install_entry, "stop_units") as units:
            message = self.refusal(install_entry.stop, CONFIG_LOGICAL, prefix=self.prefix,
                                   service_uid=self.uid, expected_assignment_id="larch-02")
        self.assertIn("другому заданию", message)
        units.assert_not_called()

    def test_verify_absent_requires_not_found(self):
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, b"not-found\n", b"")):
            self.assertEqual(install_entry.verify_absent(ASSIGNMENT),
                             {"status": "absent_verified", "assignment_id": ASSIGNMENT})
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, b"loaded\n", b"")):
            self.assertIn("установлен", self.refusal(install_entry.verify_absent, ASSIGNMENT))

    def test_verify_closed_accepts_absent_or_stopped_units_only(self):
        # Просмотр экзаменатора (#49) открывается только при закрытом СЕЙЧАС candidate-входе.
        answers = {"LoadState": b"not-found\n", "ActiveState": b"inactive\n"}

        def fake_run(command, **kwargs):
            property_name = command[command.index("-p") + 1]
            return subprocess.CompletedProcess(command, 0, answers[property_name], b"")

        with mock.patch.object(install_entry.subprocess, "run", side_effect=fake_run) as run:
            self.assertEqual(install_entry.verify_closed(ASSIGNMENT),
                             {"status": "closed", "assignment_id": ASSIGNMENT})
            # Юнитов нет: ActiveState не спрашивается — состояние несуществующего юнита ничего не доказывает.
            self.assertEqual([call.args[0][call.args[0].index("-p") + 1] for call in run.call_args_list],
                             ["LoadState", "LoadState"])
        answers["LoadState"] = b"loaded\n"
        with mock.patch.object(install_entry.subprocess, "run", side_effect=fake_run) as run:
            self.assertEqual(install_entry.verify_closed(ASSIGNMENT)["status"], "closed")
            self.assertEqual([call.args[0][call.args[0].index("-p") + 1] for call in run.call_args_list],
                             ["LoadState", "ActiveState", "LoadState", "ActiveState"])
        # Остановлен только один из двух юнитов: второй активен — вход не закрыт.
        states = [("not-found\n", None), ("loaded\n", "active\n")]

        def second_active(command, **kwargs):
            property_name = command[command.index("-p") + 1]
            index = 0 if command[-1].endswith("entry@%s.service" % ASSIGNMENT) else 1
            value = states[index][0 if property_name == "LoadState" else 1]
            return subprocess.CompletedProcess(command, 0, value.encode(), b"")

        with mock.patch.object(install_entry.subprocess, "run", second_active):
            message = self.refusal(install_entry.verify_closed, ASSIGNMENT)
        self.assertIn("не закрыт", message)
        self.assertIn("ActiveState=active", message)

    def test_verify_closed_failed_empty_or_activating_state_and_prefix_are_refused(self):
        for load, active, expected in ((b"loaded\n", b"activating\n", "не закрыт"),
                                       (b"loaded\n", b"failed\n", "не закрыт"),
                                       (b"loaded\n", b"", "пусто"),
                                       (b"", b"inactive\n", "пусто")):
            # LoadState обязан быть строго not-found: пустой/неизвестный — не «юнита нет».
            answers = {"LoadState": load, "ActiveState": active}

            def fake_run(command, _answers=answers, **kwargs):
                return subprocess.CompletedProcess(
                    command, 0, _answers[command[command.index("-p") + 1]], b"")

            with mock.patch.object(install_entry.subprocess, "run", fake_run):
                self.assertIn(expected, self.refusal(install_entry.verify_closed, ASSIGNMENT),
                              (load, active))
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, b"", b"secret")):
            self.assertIn("кодом 1", self.refusal(install_entry.verify_closed, ASSIGNMENT))
        self.assertIn("настоящего systemd", self.refusal(install_entry.verify_closed, ASSIGNMENT,
                                                         prefix=self.prefix))

    def test_verify_absent_failed_query_is_not_absence(self):
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, b"", b"")):
            self.assertIn("кодом 1", self.refusal(install_entry.verify_absent, ASSIGNMENT))
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            self.assertIn("пусто", self.refusal(install_entry.verify_absent, ASSIGNMENT))


class StopRightsTest(EntryFixture):
    """Root-owned drop-in: только `systemctl stop` точных юнитов этого задания, visudo до публикации."""

    def setUp(self):
        super().setUp()
        self.mkdirs("/etc/sudoers.d", 0o755)

    def test_dropin_has_exact_commands_and_private_root_owned_mode(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with mock.patch.object(install_entry.subprocess, "run", fake_run):
            result = install_entry.install_stop_rights(CONFIG_LOGICAL, prefix=self.prefix,
                                                       service_uid=self.uid)
        target = self.dest(os.path.join(install_entry.SUDOERS_DIR,
                                        install_entry.STOP_SUDOERS_PREFIX + ASSIGNMENT))
        self.assertEqual(result["sudoers"], target)
        with open(target, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), install_entry.stop_sudoers_line(ASSIGNMENT))
        info = os.stat(target)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o440)
        self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(calls[0][:2], [install_entry.VISUDO, "-cf"])
        self.assertNotEqual(calls[0][2], target, "visudo -cf проверяет временный файл до публикации")

    def test_visudo_refusal_leaves_no_dropin(self):
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, b"", b"bad syntax")):
            self.assertIn("visudo", self.refusal(install_entry.install_stop_rights,
                                                 CONFIG_LOGICAL, prefix=self.prefix,
                                                 service_uid=self.uid))
        directory = self.dest(install_entry.SUDOERS_DIR)
        self.assertEqual(os.listdir(directory), [])

    def test_other_assignment_or_extra_arguments_are_not_authorized(self):
        other = install_entry.stop_sudoers_line("larch-02")
        ours = install_entry.stop_sudoers_line(ASSIGNMENT)
        self.assertNotIn("larch-02", ours)
        self.assertIn("larch-02", other)
        self.assertNotIn("larch-01", other)
        # фиксированный argv: после двух юнитов в строке ничего нет
        self.assertTrue(ours.rstrip("\n").endswith(
            "neral-lab-entry@larch-01.service"))

    def test_dropin_refused_for_unsafe_sudoers_dir(self):
        os.chmod(self.dest(install_entry.SUDOERS_DIR), 0o777)
        with mock.patch.object(install_entry.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            self.assertIn("небезопасен", self.refusal(install_entry.install_stop_rights,
                                                       CONFIG_LOGICAL, prefix=self.prefix,
                                                       service_uid=self.uid))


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
