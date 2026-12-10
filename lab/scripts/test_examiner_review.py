"""Операторский просмотр сданного решения (#49): `examiner_review.py` + SHA/mismatch lifecycle.

Без облака, Gitea, SSH и systemd: подменены только внешние границы — запуск ssh (`launch`), проба
loopback-порта и ответа Caddy, `systemctl show` candidate-входа. Настоящие — конфигурация, общий
lock задания, запись lifecycle, рендер доверенной ssh-конфигурации, закреплённый host key, private
записи туннеля и чтение state контроллера. Проверяется: туннель открывается только в
`review_running` при совпадении submitted/deployed SHA и закрытом candidate-входе; mismatch и
отсутствие деплоя — явный отказ без туннеля и без изменения материалов сдачи; адрес берётся из
state контроллера (не из устаревшего A3-кэша), host key — из прежнего pin; повтор, закрытие и
`destroy` не оставляют туннель живым.
"""

import json
import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import deploy_assignment
import examiner_review
import install_entry
import lab_lifecycle

SHA1 = "a" * 40
SHA2 = "b" * 40
# Адрес ВМ до сдачи (A3-кэш + pin) и после resume (state контроллера): разные значения.
OLD_ENDPOINT = "203.0.113.42"
NEW_ENDPOINT = "198.51.100.9"
KNOWN_HOST_LINE = "%s ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticHostKeyMaterial\n" % OLD_ENDPOINT
PORT = 18080


class FakeProcess:
    """Доверенный ssh-туннель в тесте: процесс жив, пока его не остановят.

    `arguments` — argv процесса, который вернёт `_process_arguments` (настоящего `/proc/<pid>`
    для synthetic pid нет). Пустой argv — процесс закончился/zombie, порт туннеля закрыт.
    """

    def __init__(self, caddy=None, forward_ok=True, arguments=None):
        self.pid = 424242
        self.returncode = None
        self.killed = False
        self.caddy = caddy
        self.arguments = list(arguments) if arguments is not None else []
        # Живой ssh с рабочим forward держит loopback-порт; ExitOnForwardFailure — процесс без порта.
        if forward_ok and caddy is not None:
            caddy.listening = True

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.arguments = []
        if self.caddy is not None:
            self.caddy.listening = False

    def wait(self, timeout=None):
        return self.returncode


class FakeCaddy:
    """Состояние loopback-порта и ответ гостевого Caddy через туннель."""

    def __init__(self):
        self.listening = False
        self.status = None
        self.probes = 0

    def port_in_use(self, port):
        return self.listening

    def probe(self, port):
        self.probes += 1
        return self.status


class ExitedProcess:
    def __init__(self, code):
        self.pid = 424243
        self.returncode = code
        self.arguments = []

    def poll(self):
        return self.returncode

    def kill(self):
        raise AssertionError("уже завершившийся ssh не требует kill")

    def wait(self, timeout=None):
        return self.returncode


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.state_dir = os.path.join(root, "deploy")
        os.mkdir(self.state_dir, 0o700)
        self.yc_dir = os.path.join(root, "yc")
        os.mkdir(self.yc_dir, 0o700)
        self.password = os.path.join(root, "page.password")
        with open(self.password, "w", encoding="utf-8") as handle:
            handle.write("synthetic-page-password\n")
        os.chmod(self.password, 0o600)
        credentials = os.path.join(root, "diagnostics-credentials.json")
        with open(credentials, "w", encoding="utf-8") as handle:
            json.dump({"origin": "https://lab-ctl.example.test:8443", "ca_file": credentials,
                       "password_file": self.password}, handle)
        os.chmod(credentials, 0o600)
        document = {
            "assignment_id": "larch-01",
            "components": ["bi"],
            "snapshot_parent": os.path.join(root, "snapshots"),
            "submission_snapshot_parent": os.path.join(root, "submission-snapshots"),
            "diagnostics_archive_parent": os.path.join(root, "diagnostics-archives"),
            "diagnostics_credentials": credentials,
            "assignment_state": os.path.join(root, "a3.json"),
            "ssh_key": os.path.join(root, "key"),
            "known_hosts": os.path.join(root, "known_hosts"),
            "gitea_state": os.path.join(root, "gitea.json"),
            "task_file": os.path.join(root, "README.md"),
            "state_dir": self.state_dir,
        }
        self.config_path = os.path.join(root, "assignment.json")
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        os.chmod(self.config_path, 0o600)
        self.config = deploy_assignment.load_config(self.config_path)
        # A3-кэш: адрес до сдачи и pin host key — как оставила их работа кандидата.
        with open(document["assignment_state"], "w", encoding="utf-8") as handle:
            json.dump({"assignment_id": "larch-01", "status": "ready", "vm_id": "epd-synthetic",
                       "public_ip": OLD_ENDPOINT}, handle)
        os.chmod(document["assignment_state"], 0o600)
        with open(document["known_hosts"], "w", encoding="utf-8") as handle:
            handle.write(KNOWN_HOST_LINE)
        os.chmod(document["known_hosts"], 0o600)
        with open(document["ssh_key"], "w", encoding="utf-8") as handle:
            handle.write("synthetic-key-material")
        os.chmod(document["ssh_key"], 0o600)
        # Внешние границы: съёмок сдачи/архива, yc, systemd, ssh-процесс и сеть.
        self.yc_calls = []
        self.entry_states = {}          # unit -> (LoadState, ActiveState); нет ключа — not-found
        self.caddy = FakeCaddy()
        self.process = FakeProcess(self.caddy, forward_ok=False)
        self.launches = []
        self.real_verify_closed = install_entry.verify_closed
        # Отказ готовности туннеля проверяется без минутного ожидания.
        patch = mock.patch.object(examiner_review, "START_TIMEOUT", 0.6)
        patch.start()
        self.addCleanup(patch.stop)
        patches = [
            mock.patch.object(lab_lifecycle, "_snapshot_submission", self.snapshot_ok),
            mock.patch.object(lab_lifecycle, "_archive_diagnostics", self.archive_ok),
            mock.patch.object(install_entry, "verify_closed", self.entry_closed),
            mock.patch.object(install_entry.subprocess, "run", self.systemctl),
            mock.patch.object(examiner_review.shutil, "which", lambda name: "/usr/bin/ssh"),
            # Живость туннеля — argv текущего fake-процесса (настоящего /proc/<pid> нет).
            mock.patch.object(examiner_review, "_process_arguments",
                               side_effect=lambda pid: list(self.process.arguments)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    # --- doubles внешних шагов
    def snapshot_ok(self, config, sha, source=None, fetch=None):
        return {"status": lab_lifecycle.SNAPSHOT_ARCHIVED, "assignment_id": "larch-01",
                "commit": sha, "destination": "/var/lib/neral-lab/submission-snapshots/larch-01/" + sha,
                "total_files": 0, "total_bytes": 0, "manifest_sha256": "0" * 64,
                "reused": False}

    def archive_ok(self, config, sha, archive=None, credentials=None, frozen=None):
        return {"status": lab_lifecycle.DIAGNOSTICS_ARCHIVED, "assignment_id": "larch-01",
                "submitted_sha": sha, "generation": "d" * 32,
                "destination": os.path.join(config.diagnostics_archive_parent, "larch-01", "d" * 32),
                "manifest_sha256": "1" * 64, "reused": False}

    def yc(self, code=0, err=""):
        def run(arguments):
            self.yc_calls.append(list(arguments))
            if arguments[0] == "review-start":
                self.write_yc_state()
            return code, "", err
        return run

    def entry_closed(self, assignment_id):
        # Настоящий `verify_closed` поверх подменённого systemctl: статус candidate-входа
        # задаётся `entry_states`, переходы — реальные.
        return self.real_verify_closed(assignment_id)

    def systemctl(self, command, **kwargs):
        unit = command[-1]
        load, active = self.entry_states.get(unit, ("not-found", None))
        value = load if command[command.index("-p") + 1] == "LoadState" else (active or "")
        return subprocess.CompletedProcess(command, 0, (value + "\n").encode(), b"")

    def launch(self, command, env, stderr, forward_ok=True):
        self.launches.append(list(command))
        self.caddy.status = examiner_review.GUEST_UNAUTHORIZED
        self.process = FakeProcess(self.caddy, forward_ok=forward_ok, arguments=command)
        return self.process

    def write_yc_state(self, ip=NEW_ENDPOINT, phase=lab_lifecycle.PHASE_REVIEW, status="ready",
                       lifecycle=lab_lifecycle.MODE_REVIEW_RETAINED, mode=0o600):
        path = os.path.join(self.yc_dir, "larch-01.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"lifecycle": lifecycle, "phase": phase, "status": status,
                       "vm_id": "epd-synthetic", "public_ip": ip,
                       "candidate_deadline": int(time.time()) + 3600}, handle)
        os.chmod(path, mode)
        return self.yc_dir

    def open(self, port=PORT, **overrides):
        arguments = {"yc_state_dir": self.yc_dir, "port": port, "launch": self.launch,
                     "probe": self.caddy.probe, "port_in_use": self.caddy.port_in_use}
        arguments.update(overrides)
        return examiner_review.open_review(self.config, **arguments)

    def refuse(self, step=None, **overrides):
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open(**overrides)
        if step is not None:
            self.assertEqual(raised.exception.step, step, raised.exception)
        if step != "tunnel":
            self.assertEqual(self.launches, [])
        return str(raised.exception)

    def reviewed(self, deployed=SHA1, submitted=SHA2):
        """Подтверждённая сдача → review-start: на ВМ работает `deployed`, сдан `submitted`."""
        if deployed is not None:
            deploy_assignment.write_last_deployed(self.config, deployed)

        class Gitea:
            def head(self, assignment_id):
                return submitted

            def revoke(self, assignment_id):
                return {"blocked": True, "tokens_deleted": 1, "keys_deleted": 0}
        lab_lifecycle.finish(self.config, client=Gitea(), yc=self.yc())
        lab_lifecycle.review_start(self.config, yc=self.yc())
        return self.document()

    def document(self):
        return deploy_assignment.read_lifecycle(self.config)

    def tunnel_state_path(self):
        return os.path.join(deploy_assignment._assignment_dir(self.config),
                            examiner_review.TUNNEL_STATE_NAME)

    def tunnel_config_path(self):
        return os.path.join(deploy_assignment._assignment_dir(self.config),
                            examiner_review.TUNNEL_CONFIG_NAME)

    def live(self):
        """Считать туннель живым: как `/proc` настоящего ssh, пока процесс не остановлен."""
        self.process.arguments = ["/usr/bin/ssh", "-F", self.tunnel_config_path(), "-N",
                                   examiner_review.REVIEW_HOST_ALIAS]

    # --- sha_status: сданный код ≠ работающая версия
    def test_sha_status_distinguishes_match_mismatch_and_no_deploy(self):
        document = self.reviewed()
        self.assertEqual(document["submitted_sha"], SHA2)
        self.assertEqual(document["deployed_sha"], SHA1)
        self.assertEqual(lab_lifecycle.sha_status(document),
                         {"status": lab_lifecycle.SHA_MISMATCH, "submitted_sha": SHA2,
                          "deployed_sha": SHA1})
        self.assertEqual(lab_lifecycle.sha_status(dict(document, deployed_sha=SHA2))["status"],
                         lab_lifecycle.SHA_MATCH)
        self.assertEqual(lab_lifecycle.sha_status(dict(document, deployed_sha=None)),
                         {"status": lab_lifecycle.SHA_NOT_DEPLOYED, "submitted_sha": SHA2,
                          "deployed_sha": None})
        self.assertEqual(lab_lifecycle.sha_status(None)["status"], lab_lifecycle.SHA_NOT_DEPLOYED)

    def test_status_reports_sha_mismatch_instead_of_claiming_submitted_version(self):
        self.reviewed(deployed=SHA1, submitted=SHA2)
        state = lab_lifecycle.status(self.config)
        self.assertEqual(state["sha"]["status"], lab_lifecycle.SHA_MISMATCH)
        self.assertEqual(state["sha"]["submitted_sha"], SHA2)
        self.assertEqual(state["sha"]["deployed_sha"], SHA1)
        # Та же запись с совпадающим деплоем: статус соответствия честно меняется на match.
        document = dict(self.document(), deployed_sha=SHA2)
        deploy_assignment.write_lifecycle(self.config, document)
        self.assertEqual(lab_lifecycle.status(self.config)["sha"]["status"], lab_lifecycle.SHA_MATCH)

    # --- отказы до запуска ssh
    def test_sha_mismatch_refuses_review_without_tunnel_or_state_change(self):
        self.reviewed(deployed=SHA1, submitted=SHA2)
        before = json.dumps(self.document(), sort_keys=True)
        message = self.refuse(step="sha")
        self.assertIn("НЕ подтверждено", message)
        self.assertIn(SHA1[:12], message)
        self.assertIn(SHA2[:12], message)
        self.assertIn("redeploy", message)
        # Материалы сдачи неизменны: lifecycle/SHA/фаза не переписываются, redeploy нет.
        self.assertEqual(json.dumps(self.document(), sort_keys=True), before)
        self.assertFalse(os.path.exists(self.tunnel_state_path()))
        self.assertEqual(deploy_assignment.read_last_deployed(self.config)["deployed_sha"], SHA1)

    def test_no_successful_deploy_refuses_review_as_not_deployed(self):
        self.reviewed(deployed=None)
        self.assertIsNone(self.document()["deployed_sha"])
        message = self.refuse(step="sha")
        self.assertIn("успешного деплоя нет", message)
        self.assertIn("снимке сдачи", message)

    def test_review_refused_before_finish_and_without_review_start(self):
        # finish не выполнялся — отказ до любых проверок адреса/входа и до ssh.
        deploy_assignment.write_last_deployed(self.config, SHA2)
        self.write_yc_state()
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open()
        self.assertEqual(raised.exception.step, "review")
        self.assertEqual(self.launches, [])
        self.assertEqual(self.yc_calls, [])
        # Подтверждённая сдача (finished), но review-start не выполнялся: ВМ STOPPED, доступа нет.
        self.reviewed(deployed=SHA2, submitted=SHA2)
        document = dict(self.document(), phase=lab_lifecycle.PHASE_FINISHED)
        deploy_assignment.write_lifecycle(self.config, document)
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open()
        self.assertEqual(raised.exception.step, "review")
        # review_running, но подтверждение сдачи повреждено (вход не закрыт) — отказ.
        document = dict(document, phase=lab_lifecycle.PHASE_REVIEW,
                        steps=dict(document["steps"], entry={"status": "failed"}))
        deploy_assignment.write_lifecycle(self.config, document)
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open()
        self.assertEqual(raised.exception.step, "review")
        self.assertEqual(self.launches, [])

    def test_open_candidate_entry_refuses_review(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        tunnel, entry = install_entry.unit_instance_names("larch-01")
        self.entry_states = {tunnel: ("loaded", "active")}
        self.assertIn("не закрыт", self.refuse(step="entry"))
        self.entry_states = {tunnel: ("not-found", None), entry: ("loaded", "activating")}
        self.assertIn("не закрыт", self.refuse(step="entry"))
        # Остановленный (installed, inactive) вход закрыт: `stop` не делает disable, юнит не работает.
        self.entry_states = {tunnel: ("loaded", "inactive"), entry: ("loaded", "inactive")}
        self.assertEqual(self.open()["candidate_entry"], "closed")
        self.assertEqual(len(self.launches), 1)

    def test_address_comes_from_controller_state_not_from_stale_a3_cache(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        result = self.open()
        with open(self.tunnel_config_path(), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("HostName %s" % NEW_ENDPOINT, text)
        self.assertNotIn("HostName %s" % OLD_ENDPOINT, text)
        self.assertEqual(result["status"], "open")

    def test_review_refused_when_controller_state_is_not_review_running_ready(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.write_yc_state(phase=lab_lifecycle.PHASE_FINISHING)
        self.assertIn("review_running/ready", self.refuse(step="address"))
        self.write_yc_state(status="stopped", ip=None)
        self.assertIn("review_running/ready", self.refuse(step="address"))
        self.write_yc_state(ip=None)
        self.assertIn("literal-адреса", self.refuse(step="address"))
        self.write_yc_state(ip="lab-ctl.example.test")
        self.refuse(step="address")
        self.write_yc_state(lifecycle="legacy")
        self.assertIn("review-retained", self.refuse(step="address"))
        self.write_yc_state(mode=0o644)
        self.assertIn("небезопасен", self.refuse(step="address"))

    def test_review_refused_without_pinned_host_key_or_private_key(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        # Pin есть только для прежнего адреса: после resume сверка идёт по HostKeyAlias=pin.
        self.assertEqual(self.open()["status"], "open")
        with open(self.tunnel_config_path(), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("HostKeyAlias %s" % OLD_ENDPOINT, text)
        with mock.patch.object(examiner_review.os, "kill",
                               side_effect=lambda pid, sig: self.process.kill()):
            self.assertEqual(examiner_review.close_review(self.config)["was_open"], True)
        self.assertFalse(self.caddy.listening)
        self.launches.clear()
        with open(self.config.known_hosts, "w", encoding="utf-8") as handle:
            handle.write("192.0.2.1 ssh-ed25519 AAAASyntheticHostKeyMaterial\n")
        self.assertIn("host key", self.refuse(step="host_key"))
        # A3-кэш (источник pin) относится к другому заданию — pin не принимается.
        with open(self.config.known_hosts, "w", encoding="utf-8") as handle:
            handle.write(KNOWN_HOST_LINE)
        with open(self.config.assignment_state, "w", encoding="utf-8") as handle:
            json.dump({"assignment_id": "larch-02", "status": "ready", "vm_id": "x",
                       "public_ip": OLD_ENDPOINT}, handle)
        self.assertIn("другому заданию", self.refuse(step="host_key"))
        with open(self.config.assignment_state, "w", encoding="utf-8") as handle:
            json.dump({"assignment_id": "larch-01", "status": "ready", "vm_id": "x",
                       "public_ip": OLD_ENDPOINT}, handle)
        os.chmod(self.config.ssh_key, 0o644)
        self.assertIn("0600", self.refuse(step="key"))

    def test_busy_loopback_port_is_refused_before_ssh(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.caddy.listening = True
        message = self.refuse(step="port", port_in_use=lambda port: True)
        self.assertIn("уже слушается", message)
        self.caddy.listening = False
        self.refuse(step="port", port=80)
        self.refuse(step="port", port=True)
        self.refuse(step="port", port=70000)

    # --- happy path, повтор, ssh-отказы
    def test_open_runs_pinned_loopback_tunnel_and_reports_sha_snapshot_and_password_file(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        result = self.open()
        self.assertEqual(result["status"], "open")
        self.assertEqual(result["port"], PORT)
        self.assertEqual(result["sha"]["status"], lab_lifecycle.SHA_MATCH)
        self.assertEqual(result["candidate_entry"], "closed")
        self.assertEqual(result["basic_auth_user"], "candidate")
        self.assertEqual(result["password_file"], self.password)      # путь, не значение
        self.assertEqual(result["submission_snapshot"],
                         "/var/lib/neral-lab/submission-snapshots/larch-01/" + SHA2)
        self.assertEqual(result["urls"], {
            "page": "http://127.0.0.1:18080/", "airflow": "http://127.0.0.1:18080/airflow/",
            "bi": "http://127.0.0.1:18080/bi/",
            "clickhouse": "http://127.0.0.1:18080/clickhouse/"})
        dumped = json.dumps(result)
        for secret in ("synthetic-page-password", "synthetic-key-material", NEW_ENDPOINT,
                       OLD_ENDPOINT):
            self.assertNotIn(secret, dumped)
        self.assertEqual(self.launches, [["/usr/bin/ssh", "-F", self.tunnel_config_path(),
                                          "-N", examiner_review.REVIEW_HOST_ALIAS]])
        with open(self.tunnel_state_path(), encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["pid"], self.process.pid)
        self.assertEqual(state["port"], PORT)
        self.assertEqual(stat.S_IMODE(os.stat(self.tunnel_state_path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.tunnel_config_path()).st_mode), 0o600)
        # Повтор при живом подтверждённом сейчас туннеле — уже открыт, без второго процесса.
        result = self.open()
        self.assertEqual(result["status"], "already_open")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(result["port"], PORT)

    # --- повторный open: живой ssh — ещё не готовый доступ
    def reopen(self, old):
        """Повторный `open`: SIGTERM старого туннеля доходит до его fake-процесса."""
        with mock.patch.object(examiner_review.os, "kill", side_effect=lambda pid, sig: old.kill()):
            return self.open()

    def test_reopen_does_not_trust_live_process_without_caddy_401(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        old = self.process
        for attempt, (status, listening) in enumerate(((None, False), (502, True), (None, True)), 1):
            # Живой ssh после обрыва/остановки ВМ: порт не отвечает или Caddy отвечает не 401.
            self.caddy.status, self.caddy.listening = status, listening
            result = self.reopen(old)
            self.assertEqual(result["status"], "open")        # не already_open
            self.assertEqual(len(self.launches), attempt + 1)
            self.assertTrue(old.killed)
            old = self.process
            self.assertEqual(self.tunnel_pids(), [old.pid])
        with open(self.tunnel_state_path(), encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["endpoint"], NEW_ENDPOINT)
        self.assertTrue(self.caddy.listening)

    def tunnel_pids(self):
        """Pid из записи туннеля ([] — записи нет)."""
        state = examiner_review.read_tunnel_state(self.config)
        return [] if state is None else [state["pid"]]

    def test_reopen_after_resume_with_new_address_recreates_tunnel(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        old = self.process
        self.caddy.status = examiner_review.GUEST_UNAUTHORIZED      # прежний туннель ещё отвечает
        # resume со сменой адреса: state контроллера — новый адрес, живой туннель идёт на прежний.
        self.write_yc_state(ip="203.0.113.77")
        result = self.reopen(old)
        self.assertEqual(result["status"], "open")
        self.assertTrue(old.killed)
        self.assertEqual(len(self.launches), 2)
        with open(self.tunnel_config_path(), encoding="utf-8") as handle:
            rendered = handle.read()
        self.assertIn("HostName 203.0.113.77", rendered)
        self.assertIn("HostKeyAlias %s" % OLD_ENDPOINT, rendered)
        self.assertNotIn("HostName %s" % NEW_ENDPOINT, rendered)
        with open(self.tunnel_state_path(), encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["pid"], self.process.pid)
        self.assertEqual(state["endpoint"], "203.0.113.77")

    def test_reopen_keeps_tunnel_when_controller_state_is_unconfirmed(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        old = self.process
        self.caddy.status = None                                  # готовность не подтверждена
        self.write_yc_state(status="stopped", ip=None)
        with mock.patch.object(examiner_review.os, "kill") as kill:
            with self.assertRaises(examiner_review.ReviewError) as raised:
                self.open()
        self.assertEqual(raised.exception.step, "address")
        self.assertIn("review_running/ready", str(raised.exception))
        kill.assert_not_called()
        self.assertFalse(old.killed)
        self.assertTrue(os.path.exists(self.tunnel_state_path()))
        self.assertEqual(self.tunnel_pids(), [old.pid])
        self.assertEqual(len(self.launches), 1)
        # State подтверждён снова: старый туннель закрывается, открывается новый.
        self.write_yc_state()
        self.assertEqual(self.reopen(old)["status"], "open")
        self.assertTrue(old.killed)
        self.assertEqual(len(self.launches), 2)

    def test_reopen_refuses_if_old_tunnel_survives_stop(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        self.caddy.status = None                                  # готовность не подтверждена
        # Сигналы не действуют (D-процесс): старый туннель не остановился — явный отказ, второй
        # процесс не запускается, запись сохранена (её найдут close/destroy).
        with mock.patch.object(examiner_review, "STOP_TIMEOUT", 0.2), \
                mock.patch.object(examiner_review.os, "kill") as kill:
            self.refuse(step="tunnel")
        self.assertEqual([call.args[1] for call in kill.call_args_list],
                         [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(len(self.launches), 1)
        self.assertTrue(os.path.exists(self.tunnel_state_path()))

    # --- отказ записи review-tunnel.json после запуска ssh
    def test_state_write_failure_after_launch_rolls_back_and_leaves_no_process(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        # После успешного старта ssh запись state не сохраняется: процесс остановлен и дождан,
        # записи нет, повтор close/destroy не находят туннель и не отказывают.
        write = mock.patch.object(
            deploy_assignment, "_write_private_json",
            side_effect=deploy_assignment.DeployError("review-tunnel.json не сохраняется", step="state"))
        with write, mock.patch.object(examiner_review.os, "kill") as kill:
            with self.assertRaises(examiner_review.ReviewError) as raised:
                self.open()
        self.assertEqual(raised.exception.step, "state")
        self.assertIn("не сохраняется", str(raised.exception))
        self.assertTrue(self.process.killed)
        self.assertFalse(self.caddy.listening)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(os.path.exists(self.tunnel_state_path()))
        kill.assert_not_called()
        with mock.patch.object(examiner_review.os, "kill") as kill:
            self.assertEqual(examiner_review.close_review(self.config),
                             {"status": "closed", "was_open": False})
            self.yc_calls.clear()
            destroyed = lab_lifecycle.destroy(self.config, yc=self.yc())
        kill.assert_not_called()
        self.assertEqual(destroyed["phase"], lab_lifecycle.PHASE_DESTROYED)
        self.assertEqual(destroyed["review_tunnel"], {"status": "closed"})
        self.assertEqual(self.yc_calls, [["destroy", "larch-01"]])
        self.assertFalse(os.path.exists(self.tunnel_state_path()))

    def test_ssh_exit_after_launch_removes_early_state(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        exited = ExitedProcess(255)

        def launch(command, env, stderr):
            stderr.write(b"Permission denied (publickey).\n")
            self.process = exited
            return exited
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open(launch=launch)
        self.assertEqual(raised.exception.step, "tunnel")
        self.assertIn("авторизация", str(raised.exception))
        # Запись, написанная сразу после запуска, убрана откатом; порта нет, kill не потребовался.
        self.assertEqual(self.tunnel_pids(), [])
        self.assertFalse(self.caddy.listening)

    def test_ssh_exit_reports_category_without_raw_stderr(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        cases = ((b"@@@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@@@\n"
                  b"Host key verification failed.\n198.51.100.9 secret-raw-text\n", "ключ ВМ не совпал"),
                 (b"Permission denied (publickey).\n", "авторизация"),
                 (b"bind: Address already in use\n", "занят"),
                 (b"connect to host 198.51.100.9 port 22: Connection refused\n", "недоступна"),
                 (b"something unexpected\n", "кодом 255"))
        for text, expected in cases:
            def launch(command, env, stderr, _text=text):
                stderr.write(_text)
                self.process = ExitedProcess(255)
                return self.process
            with self.assertRaises(examiner_review.ReviewError) as raised:
                self.open(launch=launch)
            self.assertEqual(raised.exception.step, "tunnel")
            message = str(raised.exception)
            self.assertIn(expected, message)
            self.assertNotIn("secret-raw-text", message)
            self.assertNotIn("198.51.100.9", message)
            self.assertFalse(os.path.exists(self.tunnel_state_path()))

    def test_unconfirmed_readiness_kills_tunnel_and_leaves_no_state(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        # Процесс жив, но loopback-порт туннеля так и не открылся.
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open(launch=lambda command, env, stderr: self.launch(
                command, env, stderr, forward_ok=False))
        self.assertEqual(raised.exception.step, "tunnel")
        self.assertIn("не подтвердил готовность", str(raised.exception))
        self.assertTrue(self.process.killed)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(os.path.exists(self.tunnel_state_path()))

    def test_caddy_answer_other_than_401_is_not_readiness(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        # Порт слушается, но Caddy ВМ отвечает не 401 (например, 502): готовность не подтверждена.
        with self.assertRaises(examiner_review.ReviewError) as raised:
            self.open(probe=lambda port: 502)
        self.assertEqual(raised.exception.step, "tunnel")
        self.assertTrue(self.process.killed)
        self.assertFalse(os.path.exists(self.tunnel_state_path()))

    # --- закрытие и destroy
    def test_close_stops_own_tunnel_and_is_idempotent(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        with mock.patch.object(examiner_review.os, "kill",
                               side_effect=lambda pid, sig: self.process.kill()) as kill:
            result = examiner_review.close_review(self.config)
        self.assertEqual(result, {"status": "closed", "was_open": True})
        self.assertEqual([call.args for call in kill.call_args_list],
                         [(self.process.pid, signal.SIGTERM)])
        self.assertFalse(self.caddy.listening)
        self.assertFalse(os.path.exists(self.tunnel_state_path()))
        # Повтор: записи нет — без сигналов.
        with mock.patch.object(examiner_review.os, "kill") as kill:
            self.assertEqual(examiner_review.close_review(self.config),
                             {"status": "closed", "was_open": False})
        kill.assert_not_called()

    def test_close_ignores_reassigned_pid_and_escalates_if_tunnel_survives(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        # После перезагрузки lab_ctl pid занят другим процессом: его не трогаем, запись устарела.
        self.process.arguments = ["/usr/bin/sshd", "user@notty"]
        with mock.patch.object(examiner_review.os, "kill") as kill:
            result = examiner_review.close_review(self.config)
        self.assertEqual(result, {"status": "closed", "was_open": False, "stale": True})
        kill.assert_not_called()
        self.assertFalse(os.path.exists(self.tunnel_state_path()))
        # Сигналы не действуют (D-процесс): SIGKILL, затем явный отказ без молчаливого успеха.
        self.caddy.listening = False
        self.open()
        with mock.patch.object(examiner_review, "STOP_TIMEOUT", 0.2), \
                mock.patch.object(examiner_review.os, "kill") as kill:
            with self.assertRaises(examiner_review.ReviewError) as raised:
                examiner_review.close_review(self.config)
        self.assertEqual(raised.exception.step, "tunnel")
        self.assertEqual([call.args[1] for call in kill.call_args_list],
                         [signal.SIGTERM, signal.SIGKILL])
        self.assertTrue(os.path.exists(self.tunnel_state_path()))

    def test_finished_process_after_controller_reboot_is_stale_state(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        self.process.kill()                # процесс закончился (перезагрузка lab_ctl), запись осталась
        with mock.patch.object(examiner_review.os, "kill") as kill:
            self.assertEqual(examiner_review.close_review(self.config),
                             {"status": "closed", "was_open": False, "stale": True})
        kill.assert_not_called()
        # Новый open при устаревшей записи не считает туннель живым и открывает заново.
        self.assertEqual(self.open()["status"], "open")

    def test_corrupt_or_foreign_tunnel_state_is_refused(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        path = self.tunnel_state_path()
        for raw in ("{broken", json.dumps({"assignment_id": "larch-02", "pid": 1, "port": PORT}),
                    json.dumps({"assignment_id": "larch-01", "pid": 0, "port": PORT})):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(raw)
            os.chmod(path, 0o600)
            with self.assertRaises(examiner_review.ReviewError) as raised:
                examiner_review.close_review(self.config)
            self.assertEqual(raised.exception.step, "state")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"assignment_id": "larch-01", "pid": 424242, "port": PORT}))
        os.chmod(path, 0o644)
        with self.assertRaises(examiner_review.ReviewError) as raised:
            examiner_review.close_review(self.config)
        self.assertEqual(raised.exception.step, "state")

    def test_destroy_closes_review_tunnel_before_cloud_destroy(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        self.yc_calls.clear()
        with mock.patch.object(examiner_review.os, "kill",
                               side_effect=lambda pid, sig: self.process.kill()):
            result = lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_DESTROYED)
        self.assertEqual(result["review_tunnel"], {"status": "closed"})
        self.assertFalse(os.path.exists(self.tunnel_state_path()))
        self.assertFalse(self.caddy.listening)
        self.assertEqual(self.yc_calls, [["destroy", "larch-01"]])
        # Повтор после удаления — без действий и без сигналов.
        with mock.patch.object(examiner_review.os, "kill") as kill:
            self.assertEqual(lab_lifecycle.destroy(self.config, yc=self.yc())["phase"],
                             lab_lifecycle.PHASE_DESTROYED)
        kill.assert_not_called()
        self.assertEqual(self.yc_calls, [["destroy", "larch-01"]])

    def test_destroy_refused_while_review_tunnel_cannot_stop(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        self.open()
        with mock.patch.object(examiner_review, "STOP_TIMEOUT", 0.2), \
                mock.patch.object(examiner_review.os, "kill"):
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(raised.exception.step, "review_tunnel")
        self.assertNotIn(["destroy", "larch-01"], self.yc_calls)
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_REVIEW)

    def test_busy_lock_refuses_open_and_close(self):
        self.reviewed(deployed=SHA2, submitted=SHA2)
        fd = deploy_assignment.try_lock(self.config)
        try:
            with self.assertRaises(examiner_review.ReviewError) as raised:
                self.open()
            self.assertEqual(raised.exception.step, "lock")
            with self.assertRaises(examiner_review.ReviewError) as raised:
                examiner_review.close_review(self.config)
            self.assertEqual(raised.exception.step, "lock")
        finally:
            deploy_assignment._unlock(fd)
        self.assertEqual(self.launches, [])

    def test_cli_refusal_exit_code_is_safe_and_success_prints_json(self):
        import contextlib
        import io
        self.reviewed(deployed=SHA1, submitted=SHA2)
        argv = ["open", "--deploy-config", self.config_path, "--yc-state-dir", self.yc_dir]
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(examiner_review, "_launch", side_effect=self.launch), \
                mock.patch.object(examiner_review, "_port_in_use", self.caddy.port_in_use), \
                mock.patch.object(examiner_review, "_probe", self.caddy.probe), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = examiner_review.main(argv)
        self.assertEqual(code, 2)
        self.assertIn("НЕ подтверждено", err.getvalue())
        self.assertIn("(шаг: sha)", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        # SHA в lifecycle заморожены: mismatch не «чинится» повторным finish. Для happy path —
        # запись сдачи, где успешный деплой точного SHA произошёл ДО сдачи.
        deploy_assignment._write_private_json(
            self.config, deploy_assignment.LIFECYCLE_NAME,
            dict(self.document(), submitted_sha=SHA2, deployed_sha=SHA2))
        with mock.patch.object(examiner_review, "_launch", side_effect=self.launch), \
                mock.patch.object(examiner_review, "_port_in_use", self.caddy.port_in_use), \
                mock.patch.object(examiner_review, "_probe", self.caddy.probe), \
                mock.patch.object(examiner_review.os, "kill",
                                  side_effect=lambda pid, sig: self.process.kill()), \
                contextlib.redirect_stdout(out):
            self.assertEqual(examiner_review.main(argv), 0)
            self.assertEqual(examiner_review.main(argv + ["--port", "80"]), 2)
            self.assertEqual(examiner_review.main(["close", "--deploy-config", self.config_path]), 0)
        statuses = [json.loads(line)["status"] for line in out.getvalue().strip().splitlines()]
        self.assertEqual(statuses, ["open", "closed"])
        self.assertNotIn("synthetic-page-password", out.getvalue())
        self.assertNotIn(NEW_ENDPOINT, out.getvalue())
        self.assertFalse(os.path.exists(self.tunnel_state_path()))



if __name__ == "__main__":
    unittest.main()
