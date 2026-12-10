"""Операторская сдача/проверка/удаление Lab (#42) — без облака, Gitea, SSH и systemd.

Подменены только внешние шаги (Gitea-клиент, `yc_vm.py`, остановка/проверка входа); настоящие
конфигурация, общий lock, фиксация SHA, запись состояния и guard автодеплоя — из
`deploy_assignment`. Проверяется: сдача фиксирует submitted/deployed SHA один раз и не даёт новому
push их заменить; ошибка отзыва, stop ВМ или закрытия входа не выдаётся за успешную сдачу и повтор
доводит шаги; `review-start` возможен только по подтверждённой сдаче (partial revoke/entry-stop —
отказ без облачного запуска); повторный `finish` не откатывает терминальную фазу назад; переходы
идут под общим lock; отсутствие `--entry-config` не доказывает отсутствие входа; `deadline`
закрывает задание по candidate_deadline и никогда не удаляет ВМ.
"""

import hashlib
import json
import os
import stat
import tempfile
import time
import unittest
from unittest import mock

import archive_diagnostics
import deploy_assignment
import fetch_solution
import gitea_api
import install_entry
import lab_lifecycle

SHA1 = "a" * 40
SHA2 = "b" * 40
SHA3 = "c" * 40


class FakeGitea:
    def __init__(self, head_sha=SHA2, blocked=True, error=None):
        self.head_sha = head_sha
        self.blocked = blocked
        self.error = error
        self.head_calls = 0
        self.revoked = 0

    def head(self, assignment_id):
        self.head_calls += 1
        return self.head_sha

    def revoke(self, assignment_id):
        self.revoked += 1
        if self.error is not None:
            raise self.error
        return {"assignment": assignment_id, "user": "u", "blocked": self.blocked,
                "tokens_deleted": 1, "keys_deleted": 0, "cookie": gitea_api.COOKIE_UNVERIFIED}


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.state_dir = os.path.join(root, "deploy")
        os.mkdir(self.state_dir, 0o700)
        self.config_path = os.path.join(root, "assignment.json")
        document = {
            "assignment_id": "larch-01",
            "components": ["bi"],
            "snapshot_parent": os.path.join(root, "snapshots"),
            "submission_snapshot_parent": os.path.join(root, "submission-snapshots"),
            "diagnostics_archive_parent": os.path.join(root, "diagnostics-archives"),
            "diagnostics_credentials": os.path.join(root, "diagnostics-credentials.json"),
            "assignment_state": os.path.join(root, "a3.json"),
            "ssh_key": os.path.join(root, "key"),
            "known_hosts": os.path.join(root, "known_hosts"),
            "gitea_state": os.path.join(root, "gitea.json"),
            "task_file": os.path.join(root, "README.md"),
            "state_dir": self.state_dir,
        }
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        os.chmod(self.config_path, 0o600)
        self.config = deploy_assignment.load_config(self.config_path)
        self.yc_calls = []
        self.yc_dir = os.path.join(root, "yc")
        os.mkdir(self.yc_dir, 0o700)
        # системные вызовы входа подменяются: в тесте нет настоящего systemd. По умолчанию входа нет.
        self._verify_absent = install_entry.verify_absent
        install_entry.verify_absent = self.absent
        self.addCleanup(setattr, install_entry, "verify_absent", self._verify_absent)
        self._install_entry_stop = install_entry.stop
        install_entry.stop = self.stopped
        self.addCleanup(setattr, install_entry, "stop", self._install_entry_stop)
        self.entry_calls = []
        # По умолчанию immutable снимок сдачи успешен; отдельные тесты подменяют на отказ.
        self._snapshot_submission = lab_lifecycle._snapshot_submission
        lab_lifecycle._snapshot_submission = self.snapshot_ok
        self.addCleanup(setattr, lab_lifecycle, "_snapshot_submission", self._snapshot_submission)
        # По умолчанию архив диагностики успешен (граница сети подменена — сокеты в тестах запрещены);
        # отдельные тесты подменяют на отказ или проверяют настоящий архивный модуль с fake transport.
        self.archive_calls = []
        self._archive_diagnostics = lab_lifecycle._archive_diagnostics
        lab_lifecycle._archive_diagnostics = self.archive_ok
        self.addCleanup(setattr, lab_lifecycle, "_archive_diagnostics", self._archive_diagnostics)

    # --- helpers
    def deploy_sha(self, sha=SHA1):
        deploy_assignment.write_last_deployed(self.config, sha)

    def archive_ok(self, config, sha, archive=None, credentials=None, frozen=None):
        self.archive_calls.append(sha)
        return {"status": lab_lifecycle.DIAGNOSTICS_ARCHIVED,
                "assignment_id": config.assignment_id, "submitted_sha": sha,
                "generation": "d" * 32,
                "destination": os.path.join(config.diagnostics_archive_parent,
                                             config.assignment_id, "d" * 32),
                "collected_at": "2026-12-10T09:00:00+00:00", "stale": False,
                "evidence_status": "complete", "evidence_partial": False,
                "source_statuses": {}, "total_files": 0, "total_bytes": 0,
                "manifest_sha256": "1" * 64, "reused": False}

    def archive_fail(self, config, sha, archive=None, credentials=None, frozen=None):
        self.archive_calls.append(sha)
        raise lab_lifecycle.LifecycleError("архив диагностики не сохранён", step="diagnostics")

    def snapshot_ok(self, config, sha, source=None, fetch=None):
        return {"status": lab_lifecycle.SNAPSHOT_ARCHIVED, "assignment_id": config.assignment_id,
                "commit": sha,
                "destination": os.path.join(config.submission_snapshot_parent,
                                           config.assignment_id, sha),
                "total_files": 0, "total_bytes": 0, "manifest_sha256": "0" * 64,
                "reused": False}

    def snapshot_fail(self, config, sha, source=None, fetch=None):
        raise lab_lifecycle.LifecycleError("снимок сдачи не сохранён", step="snapshot")

    def yc(self, code=0, err=""):
        def run(arguments):
            self.yc_calls.append(list(arguments))
            return code, "", err
        return run

    def absent(self, assignment_id, prefix="/"):
        self.entry_calls.append(["verify_absent", assignment_id])
        return {"status": "absent_verified", "assignment_id": assignment_id}

    def stopped(self, config_path, prefix="/", service_uid=None, expected_assignment_id=None):
        self.entry_calls.append(["stop", config_path])
        return {"status": "stopped", "assignment_id": "larch-01"}

    def write_entry_config(self, assignment_id, name="foreign-entry.json"):
        path = os.path.join(self.tmp.name, name)
        document = {
            "assignment_id": assignment_id,
            "entry_host": "lab-ctl.example.test",
            "entry_port": 8443,
            "assignment_state": os.path.join(self.tmp.name, "foreign-a3.json"),
            "ssh_key": os.path.join(self.tmp.name, "foreign-key"),
            "known_hosts": os.path.join(self.tmp.name, "foreign-known_hosts"),
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        os.chmod(path, 0o600)
        return path

    def document(self):
        return deploy_assignment.read_lifecycle(self.config)

    def yc_state(self, deadline, lifecycle=lab_lifecycle.MODE_REVIEW_RETAINED, mode=0o600):
        path = os.path.join(self.yc_dir, "larch-01.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"lifecycle": lifecycle, "candidate_deadline": deadline,
                       "phase": "active"}, handle)
        os.chmod(path, mode)
        return self.yc_dir

    def finished(self, client=None):
        return lab_lifecycle.finish(self.config, client=client or FakeGitea(), yc=self.yc())

    # --- фиксация SHA
    def test_finish_freezes_submitted_and_deployed_once(self):
        self.deploy_sha(SHA1)
        client = FakeGitea(head_sha=SHA2)
        result = lab_lifecycle.finish(self.config, client=client, yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result["submitted_sha"], SHA2)
        self.assertEqual(result["deployed_sha"], SHA1)
        self.assertEqual(result["steps"]["revoke"]["blocked"], True)
        self.assertEqual(result["steps"]["revoke"]["cookie"], gitea_api.COOKIE_UNVERIFIED)
        self.assertEqual(result["steps"]["entry"]["status"], "absent_verified")
        # новый push (head=SHA3) после сдачи не подменяет сданную версию; повтор только подтверждает
        again = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA3), yc=self.yc())
        self.assertEqual(again["submitted_sha"], SHA2)
        self.assertEqual(again["deployed_sha"], SHA1)
        self.assertEqual(again["phase"], lab_lifecycle.PHASE_FINISHED)

    def test_finish_without_deploy_records_deployed_none(self):
        result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertIsNone(result["deployed_sha"])
        self.assertEqual(result["submitted_sha"], SHA2)
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)

    # --- immutable снимок сдачи до stop/revoke (#45 C1a) ---
    def test_finish_records_snapshot_and_repeat_reuses_same_frozen_sha(self):
        self.deploy_sha(SHA1)
        calls = []

        def snapshot(config, sha):
            calls.append(sha)
            return {"status": lab_lifecycle.SNAPSHOT_ARCHIVED,
                    "assignment_id": config.assignment_id, "commit": sha,
                    "destination": os.path.join(config.submission_snapshot_parent,
                                               config.assignment_id, sha),
                    "total_files": 0, "total_bytes": 0, "manifest_sha256": "0" * 64,
                    "reused": len(calls) > 1}

        first = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA2), yc=self.yc(),
                                     snapshot=snapshot)
        self.assertEqual(first["steps"]["snapshot"]["status"], lab_lifecycle.SNAPSHOT_ARCHIVED)
        self.assertEqual(first["steps"]["snapshot"]["commit"], SHA2)
        self.assertFalse(first["steps"]["snapshot"]["reused"])
        again = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA3), yc=self.yc(),
                                     snapshot=snapshot)
        self.assertEqual(again["submitted_sha"], SHA2)
        self.assertEqual(calls, [SHA2, SHA2], "повтор не переписывает снимок новым SHA")
        self.assertTrue(again["steps"]["snapshot"]["reused"])

    def test_snapshot_failure_prevents_stop_revoke_and_keeps_finishing(self):
        self.deploy_sha(SHA1)
        lab_lifecycle._snapshot_submission = self.snapshot_fail
        client = FakeGitea()
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=client, yc=self.yc())
        self.assertEqual(raised.exception.step, "snapshot")
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(document["steps"]["snapshot"]["status"], lab_lifecycle.SNAPSHOT_FAILED)
        self.assertIn("snapshot", document["problems"][0])
        self.assertTrue(document["frozen"])
        self.assertEqual(document["submitted_sha"], SHA2)
        self.assertEqual(self.yc_calls, [], "stop ВМ не выполнялся до снимка")
        self.assertEqual(client.revoked, 0, "доступ не отзывался до снимка")
        self.assertEqual(self.entry_calls, [], "вход не закрывался до снимка")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())

    def test_snapshot_submission_uses_fetch_snapshot_submission_mode(self):
        # C1a круг1 defect 1: production call обязан звать существующий
        # fetch_snapshot(..., submission=True), а не несуществующий fetch_submission_snapshot
        # (AttributeError до fetch/архива).
        source = object()

        def fake_fetch(source_arg, assignment_id, sha, output_parent, submission=None):
            self.assertIs(source_arg, source)
            self.assertEqual(assignment_id, self.config.assignment_id)
            self.assertEqual(sha, SHA2)
            self.assertEqual(output_parent, self.config.submission_snapshot_parent)
            self.assertEqual(submission, True)
            return {"destination": os.path.join(self.config.submission_snapshot_parent,
                                                self.config.assignment_id, SHA2),
                    "manifest": {"assignment_id": self.config.assignment_id, "commit": SHA2,
                                 "kind": "submission", "files": [], "total_files": 0,
                                 "total_bytes": 0},
                    "reused": False}

        with mock.patch.object(lab_lifecycle.fetch_solution, "fetch_snapshot",
                               side_effect=fake_fetch):
            result = self._snapshot_submission(self.config, SHA2, source=source)

        self.assertEqual(result["status"], lab_lifecycle.SNAPSHOT_ARCHIVED)
        self.assertEqual(result["assignment_id"], self.config.assignment_id)
        self.assertEqual(result["commit"], SHA2)
        self.assertEqual(result["destination"],
                         os.path.join(self.config.submission_snapshot_parent,
                                      self.config.assignment_id, SHA2))
        self.assertIn("manifest_sha256", result)

    def test_finish_real_local_fetch_archive_reuse_and_tamper(self):
        # Only transport/cloud/access boundaries are doubles; freeze/fetch/snapshot are real.
        from pathlib import Path
        from test_fetch_solution import Repo

        root = Path(self.tmp.name)
        Path(self.config.submission_snapshot_parent).mkdir(mode=0o700)
        repo = Repo(root / "origin")
        repo.write("README.md", "Original submission\n")
        repo.write("docs/method.md", "Inert methodology\n")
        repo.write("sql/answer.sql", "select 1\n")
        repo.write(".agents/skills/custom/SKILL.md", "Inert instructions\n")
        submitted = repo.commit()
        repo.write("README.md", "Later push\n")
        later = repo.commit()
        token = root / "fetch-token"
        token.write_text("synthetic-local-fetch\n")
        token.chmod(0o600)
        source = fetch_solution.GiteaSource("https://gitea.example.test", "reader", str(token))
        transport = fetch_solution.Transport("file://" + str(repo.path), "file")
        real_fetch = fetch_solution.fetch_snapshot
        events = []

        def local_fetch(*args, **kwargs):
            self.assertTrue(kwargs["submission"])
            result = real_fetch(*args, transport=transport, **kwargs)
            events.append("archive")
            return result

        class OrderedGitea(FakeGitea):
            def revoke(inner, assignment_id):
                events.append("revoke")
                return super().revoke(assignment_id)

        def yc(arguments):
            events.append("stop")
            return 0, "", ""

        def close():
            events.append("entry")
            return self.absent(self.config.assignment_id)

        self.deploy_sha(SHA1)
        with mock.patch.object(lab_lifecycle, "_snapshot_submission", self._snapshot_submission), \
                mock.patch.object(fetch_solution, "fetch_snapshot", side_effect=local_fetch):
            first = lab_lifecycle.finish(self.config, client=OrderedGitea(submitted), yc=yc,
                                         close=close, source=source)
            self.assertEqual(events, ["archive", "stop", "revoke", "entry"])
            destination = Path(first["steps"]["snapshot"]["destination"])
            manifest = (destination / "manifest.json").read_bytes()
            self.assertEqual((destination / "README.md").read_text(), "Original submission\n")
            self.assertTrue((destination / ".agents/skills/custom/SKILL.md").is_file())
            events.clear()
            again = lab_lifecycle.finish(self.config, client=OrderedGitea(later), yc=yc,
                                         close=close, source=source)
            self.assertEqual(again["submitted_sha"], submitted)
            self.assertEqual(again["deployed_sha"], SHA1)
            self.assertTrue(again["steps"]["snapshot"]["reused"])
            self.assertEqual((destination / "manifest.json").read_bytes(), manifest)
            (destination / "docs/method.md").write_text("Tampered\n")
            events.clear()
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=OrderedGitea(later), yc=yc,
                                     close=close, source=source)
            self.assertEqual(raised.exception.step, "snapshot")
            self.assertEqual(events, [])  # No stop/revoke/close after failed real integrity check.
            self.assertIn("revalidation_error", self.document()["steps"]["snapshot"])

    def test_snapshot_source_config_error_is_snapshot_step(self):
        # C1a круг1 defect 1: ошибка конфигурации источника тоже внутри snapshot-step.
        with mock.patch.object(lab_lifecycle.fetch_solution.GiteaSource, "from_env",
                               side_effect=fetch_solution.FetchError("GITEA_URL не задан")):
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                self._snapshot_submission(self.config, SHA2)
        self.assertEqual(raised.exception.step, "snapshot")

    # --- C1a круг1 defect 3: повторная ошибка снимка после сдачи не откатывает подтверждённые шаги
    def test_snapshot_failure_after_finished_preserves_steps_and_revalidation(self):
        self.finished()
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(self.document()["steps"]["snapshot"]["status"],
                         lab_lifecycle.SNAPSHOT_ARCHIVED)
        self.assertTrue(lab_lifecycle.finish_confirmed(self.document()))
        lab_lifecycle._snapshot_submission = self.snapshot_fail
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "snapshot")
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(document["steps"]["snapshot"]["status"], lab_lifecycle.SNAPSHOT_ARCHIVED)
        self.assertEqual(document["steps"]["vm"]["status"], "stopped")
        self.assertEqual(document["steps"]["revoke"]["blocked"], True)
        self.assertEqual(document["steps"]["entry"]["status"], "absent_verified")
        self.assertTrue(any("revalidation" in problem for problem in document["problems"]))
        # не создаёт противоречивый terminal success: сдача остаётся подтверждённой
        self.assertTrue(lab_lifecycle.finish_confirmed(document))
        # архив диагностики при сбое ПОВТОРНОЙ сверки снимка не вызывался: шаги идут по порядку
        self.assertEqual(self.archive_calls, [SHA2])

    # --- C1b: архив очищенной диагностики вне ВМ до stop/revoke
    def test_finish_orders_code_snapshot_then_diagnostics_then_stop_revoke_entry(self):
        self.deploy_sha(SHA1)
        events = []

        def snapshot(config, sha, **kwargs):
            events.append("code-snapshot")
            return self.snapshot_ok(config, sha)

        def archive(config, sha, archive=None, credentials=None, frozen=None):
            events.append("diagnostics-archive")
            return self.archive_ok(config, sha)

        def revoke(assignment_id):
            events.append("revoke")
            return FakeGitea().revoke(assignment_id)

        def yc(arguments):
            events.append("stop")
            return 0, "", ""

        def close():
            events.append("entry")
            return self.absent(self.config.assignment_id)

        lab_lifecycle._snapshot_submission = snapshot
        lab_lifecycle._archive_diagnostics = archive
        client = FakeGitea()
        client.revoke = revoke
        result = lab_lifecycle.finish(self.config, client=client, yc=yc, close=close)
        self.assertEqual(events, ["code-snapshot", "diagnostics-archive", "stop", "revoke", "entry"])
        step = result["steps"]["diagnostics"]
        self.assertEqual(step["status"], lab_lifecycle.DIAGNOSTICS_ARCHIVED)
        self.assertEqual(step["submitted_sha"], SHA2)
        self.assertEqual(step["assignment_id"], "larch-01")
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertTrue(lab_lifecycle.finish_confirmed(result))
        # в записи lifecycle — только ссылка/поколение/статусы, без содержимого и секретов
        recorded = json.dumps(self.document()["steps"]["diagnostics"], sort_keys=True)
        self.assertIn("\"destination\":", recorded)
        self.assertIn("\"evidence_partial\": false", recorded)
        self.assertNotIn("password", recorded.lower())

    def test_diagnostics_archive_failure_prevents_stop_revoke_and_keeps_finishing(self):
        self.deploy_sha(SHA1)
        lab_lifecycle._archive_diagnostics = self.archive_fail
        client = FakeGitea()
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=client, yc=self.yc())
        self.assertEqual(raised.exception.step, "diagnostics")
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(document["steps"]["snapshot"]["status"], lab_lifecycle.SNAPSHOT_ARCHIVED)
        self.assertEqual(document["steps"]["diagnostics"]["status"], lab_lifecycle.DIAGNOSTICS_FAILED)
        self.assertEqual(document["steps"]["diagnostics"]["step"], "diagnostics")
        self.assertNotIn("vm", document["steps"], "stop ВМ не выполнялся до архива")
        self.assertEqual(self.yc_calls, [], "stop ВМ не выполнялся до архива")
        self.assertEqual(client.revoked, 0, "доступ не отзывался до архива")
        self.assertEqual(self.entry_calls, [], "вход не закрывался до архива")
        self.assertFalse(lab_lifecycle.finish_confirmed(document))
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        # повтор доводит шаги: архив того же SHA + stop/revoke/entry
        lab_lifecycle._archive_diagnostics = self.archive_ok
        result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result["steps"]["diagnostics"]["status"], lab_lifecycle.DIAGNOSTICS_ARCHIVED)
        self.assertEqual(self.archive_calls, [SHA2, SHA2])

    def test_diagnostics_archive_result_of_other_assignment_or_sha_is_refused(self):
        # Граница подмены — ВНУТРИ шага (archive callable), чтобы настоящая проверка
        # `_archive_diagnostics` (assignment/submitted_sha/status) реально выполнялась.
        good = {"status": lab_lifecycle.DIAGNOSTICS_ARCHIVED, "assignment_id": "larch-01",
                "submitted_sha": SHA2, "generation": "d" * 32, "destination": "/x/archives/larch-01/d",
                "collected_at": "2026-12-10T09:00:00+00:00", "stale": False,
                "evidence_status": "partial", "evidence_partial": True, "source_statuses": {},
                "total_files": 0, "total_bytes": 0, "manifest_sha256": "1" * 64, "reused": False}
        lab_lifecycle._archive_diagnostics = self._archive_diagnostics   # настоящий шаг
        for label, override in (("foreign assignment", {"assignment_id": "larch-02"}),
                                ("other sha", {"submitted_sha": SHA1}),
                                ("not archived", {"status": "failed"})):
            with self.subTest(label=label):
                deploy_assignment.write_lifecycle(self.config, {"assignment_id": "larch-01"})
                with mock.patch.object(archive_diagnostics, "archive_generation",
                                       return_value=dict(good, **override)), \
                        mock.patch.object(archive_diagnostics, "load_credentials",
                                          return_value=archive_diagnostics.Credentials(
                                              "https://lab-ctl.example.test", None, "/unused")):
                    with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                        lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
                self.assertEqual(raised.exception.step, "diagnostics")
                self.assertEqual(self.yc_calls, [], "stop/revoke не выполняются")
                document = self.document()
                self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHING)
                self.assertEqual(document["steps"]["diagnostics"]["status"],
                                 lab_lifecycle.DIAGNOSTICS_FAILED)

    def test_partial_evidence_archive_does_not_block_finish(self):
        # controller-delivery всегда unavailable: partial/stale — известный пробел, не блокер сдачи
        def partial(config, sha, archive=None, credentials=None, frozen=None):
            return dict(self.archive_ok(config, sha, frozen=frozen), evidence_status="partial",
                        evidence_partial=True, stale=True)
        lab_lifecycle._archive_diagnostics = partial
        result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result["steps"]["diagnostics"]["status"], lab_lifecycle.DIAGNOSTICS_ARCHIVED)
        self.assertTrue(result["steps"]["diagnostics"]["evidence_partial"])
        self.assertTrue(lab_lifecycle.finish_confirmed(result))

    def test_repeat_finish_reuses_diagnostics_archive_of_frozen_submission(self):
        self.deploy_sha(SHA1)
        first = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA2), yc=self.yc())
        again = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA3), yc=self.yc())
        self.assertEqual(again["submitted_sha"], SHA2)
        self.assertEqual(self.archive_calls, [SHA2, SHA2], "повтор не архивирует чужой SHA")
        self.assertEqual(again["steps"]["diagnostics"]["submitted_sha"], SHA2)
        self.assertEqual(again["steps"]["diagnostics"]["destination"],
                         first["steps"]["diagnostics"]["destination"])

    def test_diagnostics_revalidation_failure_after_finished_preserves_confirmed_steps(self):
        self.finished()
        before = self.document()
        self.assertTrue(lab_lifecycle.finish_confirmed(before))
        lab_lifecycle._archive_diagnostics = self.archive_fail
        self.yc_calls.clear()
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "diagnostics")
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHED)
        for step in ("snapshot", "diagnostics", "vm", "revoke", "entry"):
            self.assertEqual(document["steps"][step], before["steps"][step] if step != "diagnostics"
                             else dict(before["steps"][step],
                                       revalidation_error=document["steps"][step]["revalidation_error"]))
        self.assertEqual(document["steps"]["diagnostics"]["status"], lab_lifecycle.DIAGNOSTICS_ARCHIVED)
        self.assertTrue(any("diagnostics revalidation" in problem for problem in document["problems"]))
        self.assertTrue(lab_lifecycle.finish_confirmed(document), "подтверждённая сдача не откатывается")
        self.assertEqual(self.yc_calls, [], "повторные stop/revoke не выполнялись")

    def test_finish_confirmed_requires_archived_diagnostics(self):
        self.finished()
        document = self.document()
        self.assertTrue(lab_lifecycle.finish_confirmed(document))
        base = dict(document, steps=dict(document["steps"]))
        variants = {}
        steps = dict(base["steps"])
        steps.pop("diagnostics")
        variants["missing"] = steps
        for label, override in (("failed", {"status": "failed"}),
                                ("foreign", {"assignment_id": "larch-02"}),
                                ("other sha", {"submitted_sha": SHA1}),
                                ("bad generation", {"generation": "not-hex"}),
                                ("bad digest", {"manifest_sha256": "xyz"}),
                                ("no destination", {"destination": ""})):
            steps = dict(base["steps"])
            steps["diagnostics"] = dict(steps["diagnostics"], **override)
            variants[label] = steps
        for label, steps in variants.items():
            with self.subTest(label=label):
                candidate = dict(base, steps=steps)
                self.assertFalse(lab_lifecycle.finish_confirmed(candidate))
                deploy_assignment.write_lifecycle(self.config, candidate)
                self.yc_calls.clear()
                for transition in (lab_lifecycle.review_start, lab_lifecycle.destroy):
                    with self.assertRaises(lab_lifecycle.LifecycleError):
                        transition(self.config, yc=self.yc())
                self.assertEqual(self.yc_calls, [])

    def test_repeat_review_start_and_destroy_keep_confirmed_diagnostics(self):
        self.finished()
        step = self.document()["steps"]["diagnostics"]
        for _ in range(2):
            result = lab_lifecycle.review_start(self.config, yc=self.yc())
            self.assertEqual(result["steps"]["diagnostics"], step)
            self.assertTrue(lab_lifecycle.finish_confirmed(result))
        destroyed = lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(destroyed["steps"]["diagnostics"], step)
        self.assertEqual(self.archive_calls, [SHA2], "review/destroy не перевыдумывают архив")

    def test_deadline_runs_full_finish_with_diagnostics_archive(self):
        self.yc_state(deadline=1000)
        result = lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["status"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(self.archive_calls, [SHA2])
        self.assertEqual(self.document()["steps"]["diagnostics"]["status"],
                         lab_lifecycle.DIAGNOSTICS_ARCHIVED)
        # сбой архива по сроку — код 2 и повтор таймером
        self.archive_calls.clear()
        deploy_assignment.write_lifecycle(self.config, {"assignment_id": "larch-01"})
        lab_lifecycle._archive_diagnostics = self.archive_fail
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.deadline(self.config, now=1001, client=FakeGitea(), yc=self.yc(),
                                   yc_state_dir=self.yc_dir)
        self.assertEqual(raised.exception.step, "deadline")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)

    # --- production wiring шага архива: настоящий archive_diagnostics, подмена только сети
    # --- helper production wiring: настоящий archiver + настоящий publisher, подмена только сети
    def setup_real_archiver(self, healthy=None):
        """Настоящие archive_diagnostics/collect_diagnostics и credentials-файл; `page` — корень ВМ
        (publisher публикует поколения), Transport читает файлы publisher-а вместо HTTPS."""
        import archive_diagnostics
        import collect_diagnostics as collector
        from pathlib import Path
        root = Path(self.tmp.name)
        page = root / "vm-page"
        page.mkdir(mode=0o700)
        if healthy is None:
            healthy = {name: "line\n" for name in collector.SERVICES}
            healthy.update({"airflow-task": [], "clickhouse-query": [], "bi-build": [], "deploy": []})
        upstream = collector.publish(page, "larch-01", healthy, [])
        directory = page / "diagnostics"
        password = root / "page-password"
        password.write_text("synthetic-page\n")
        password.chmod(0o600)
        ca = root / "ca.pem"
        ca.write_text("synthetic\n")
        credentials_file = root / "diagnostics-credentials.json"
        credentials_file.write_text(json.dumps({
            "origin": "https://lab-ctl.example.test:8443", "ca_file": str(ca),
            "password_file": str(password)}))
        credentials_file.chmod(0o600)
        # конфиг задания указывает на этот credentials-файл
        with open(self.config_path, encoding="utf-8") as handle:
            document = json.load(handle)
        document["diagnostics_credentials"] = str(credentials_file)
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        self.config = deploy_assignment.load_config(self.config_path)
        Path(self.config.diagnostics_archive_parent).mkdir(mode=0o700)
        # state Gitea обязателен: из него берутся известные реквизиты кандидата
        gitea_state = Path(self.config.gitea_state)
        gitea_state.write_text(json.dumps({"assignment": "larch-01", "user": "cand-user",
                                           "password": "cand-pass", "phase": "active"}))
        gitea_state.chmod(0o600)
        lab_lifecycle._archive_diagnostics = self._archive_diagnostics   # настоящий шаг
        lab_lifecycle._snapshot_submission = self.snapshot_ok
        return page, directory, upstream

    @staticmethod
    def patch_vm_transport(directory):
        """Сетевая граница: Transport.get/json читают файлы настоящего publisher-а; счётчик
        вызовов позволяет доказать, что retry по frozen-ссылке сеть не трогает."""
        import archive_diagnostics
        calls = []

        def fake_get(inner, origin, name, pw, ca_file, limit):
            calls.append(name)
            return (directory / name).read_bytes()
        return (mock.patch.object(archive_diagnostics.Transport, "get", fake_get),
                mock.patch.object(archive_diagnostics.Transport, "json",
                                  lambda inner, origin, name, pw, ca_file, limit:
                                  json.loads((directory / name).read_bytes())),
                calls)

    def test_production_archive_step_uses_real_archiver_with_fake_transport(self):
        import archive_diagnostics
        from pathlib import Path
        _, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, _ = self.patch_vm_transport(directory)
        # Прямая подмена сетевой границы: Transport.get/json читают файлы настоящего publisher-а.
        with patch_get, patch_json:
            result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            step = result["steps"]["diagnostics"]
            self.assertEqual(step["status"], lab_lifecycle.DIAGNOSTICS_ARCHIVED)
            self.assertEqual(step["generation"], upstream["generation"])
            self.assertEqual(step["submitted_sha"], SHA2)
            destination = Path(step["destination"])
            self.assertEqual(destination, Path(self.config.diagnostics_archive_parent) / "larch-01"
                             / upstream["generation"])
            self.assertTrue((destination / archive_diagnostics.ARCHIVE_MANIFEST_NAME).is_file())
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o700)
            # повтор: реальная сверка байтов, reuse=True
            again = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            self.assertTrue(again["steps"]["diagnostics"]["reused"])
            # подмена страницы -> повторный finish отказывает в revalidation, не перезаписывая архив
            page_file = next(p for p in destination.iterdir()
                             if p.name != archive_diagnostics.ARCHIVE_MANIFEST_NAME)
            page_file.write_bytes(b'{"text": "tampered"}')
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            self.assertEqual(raised.exception.step, "diagnostics")
            self.assertIn("revalidation_error", self.document()["steps"]["diagnostics"])
            self.assertEqual(page_file.read_bytes(), b'{"text": "tampered"}')

    def test_candidate_secrets_unreadable_is_diagnostics_step_failure(self):
        # state Gitea отсутствует/испорчен: повторная очистка невозможна -> отказ шага, не молча
        lab_lifecycle._archive_diagnostics = self._archive_diagnostics
        with mock.patch.object(deploy_assignment.render_page, "read_gitea_fields",
                               side_effect=deploy_assignment.render_page.Refused("нет поля")), \
                mock.patch.object(archive_diagnostics, "archive_generation") as archive:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "diagnostics")
        archive.assert_not_called()
        self.assertEqual(self.yc_calls, [])

    def test_archive_step_reports_unsafe_credentials_as_diagnostics_failure(self):
        lab_lifecycle._archive_diagnostics = self._archive_diagnostics
        path = os.path.join(self.tmp.name, "creds.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"origin": "http://insecure", "ca_file": "/x", "password_file": "/y"}))
        os.chmod(path, 0o600)
        with open(self.config_path, encoding="utf-8") as handle:
            document = json.load(handle)
        document["diagnostics_credentials"] = path
        with open(self.config_path, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
        self.config = deploy_assignment.load_config(self.config_path)
        with mock.patch.object(archive_diagnostics, "archive_generation") as archive:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "diagnostics")
        archive.assert_not_called()
        self.assertEqual(self.yc_calls, [])

    # --- сокращённый круг C1b: frozen local archive reference до stop и retry без сети
    def test_archive_reference_is_durable_before_first_yc_stop(self):
        # Crash boundary: ссылка на архив обязана лежать в lifecycle ДО первого внешнего stop.
        # yc падает так, как упал бы процесс: исключение мимо штатной обработки шага.
        from pathlib import Path
        import archive_diagnostics
        _, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, _ = self.patch_vm_transport(directory)
        seen = {}

        def crashing_yc(arguments):
            # в момент вызова yc durable state уже содержит frozen-ссылку на архив
            seen["document"] = self.document()
            raise KeyboardInterrupt("crash during stop")
        with patch_get, patch_json:
            with self.assertRaises(KeyboardInterrupt):
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=crashing_yc)
        step = seen["document"]["steps"]["diagnostics"]
        self.assertEqual(seen["document"]["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(step["assignment_id"], "larch-01")
        self.assertEqual(step["submitted_sha"], SHA2)
        self.assertEqual(step["generation"], upstream["generation"])
        destination = Path(step["destination"])
        self.assertEqual(destination, Path(self.config.diagnostics_archive_parent) / "larch-01"
                         / upstream["generation"])
        manifest_raw = (destination / archive_diagnostics.ARCHIVE_MANIFEST_NAME).read_bytes()
        self.assertEqual(step["manifest_sha256"],
                         hashlib.sha256(json.dumps(json.loads(manifest_raw), sort_keys=True,
                                                   ensure_ascii=True).encode()).hexdigest())
        self.assertTrue((destination / archive_diagnostics.ARCHIVE_MANIFEST_NAME).is_file())
        # после crash повтор доводит шаги по сохранённой ссылке: тот же archive, stop/revoke/entry
        patch_get2, patch_json2, calls = self.patch_vm_transport(directory)
        with patch_get2, patch_json2:
            result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result["steps"]["diagnostics"]["generation"], upstream["generation"])
        self.assertEqual(calls, [], "retry по frozen-ссылке не ходит в HTTPS вход ВМ")
        self.assertTrue(lab_lifecycle.finish_confirmed(result))

    def test_retry_after_stop_failure_reuses_frozen_reference_despite_vm_refresh(self):
        # archive -> сбой stop -> ВМ опубликовала новое поколение -> retry: та же frozen-ссылка,
        # локальная сверка, сеть не используется, поколение не подменяется.
        import collect_diagnostics as collector
        from pathlib import Path
        page, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, calls = self.patch_vm_transport(directory)
        with patch_get, patch_json:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(),
                                     yc=self.yc(code=3, err="yc-vm: stop: состояние неизвестно"))
            self.assertEqual(raised.exception.step, "finish")
            frozen = self.document()["steps"]["diagnostics"]
            self.assertEqual(frozen["generation"], upstream["generation"])
            # на ВМ тем временем опубликовано новое поколение (refresh таймером)
            newer = collector.publish(page, "larch-01",
                                      {name: "newer line\n" for name in collector.SERVICES}, [])
            self.assertNotEqual(newer["generation"], upstream["generation"])
            calls.clear()
            result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        step = result["steps"]["diagnostics"]
        self.assertEqual(step["generation"], upstream["generation"], "поколение не подменено")
        self.assertEqual(step["manifest_sha256"], frozen["manifest_sha256"])
        self.assertEqual(step["destination"], frozen["destination"])
        self.assertTrue(step["reused"])
        self.assertEqual(calls, [], "retry не скачивал ничего: сверка локальная")
        # на диске остался ровно frozen архив, новое поколение ВМ не архивировалось
        self.assertEqual(os.listdir(Path(self.config.diagnostics_archive_parent) / "larch-01"),
                         [upstream["generation"]])
        self.assertTrue(lab_lifecycle.finish_confirmed(result))

    def test_finished_retry_needs_no_network(self):
        # После подтверждённой сдачи повторный finish сверяет локальный архив без HTTPS: вход ВМ
        # уже остановлен, «сеть недоступна» не должно превращаться в вечный блокер.
        import collect_diagnostics as collector
        from pathlib import Path
        page, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, calls = self.patch_vm_transport(directory)
        with patch_get, patch_json:
            first = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            self.assertEqual(first["phase"], lab_lifecycle.PHASE_FINISHED)
            # ВМ остановлена: её HTTPS-вход больше не отвечает
            collector.publish(page, "larch-01",
                              {name: "unreachable\n" for name in collector.SERVICES}, [])
            calls.clear()
            with mock.patch.object(archive_diagnostics.Transport, "get",
                                   side_effect=archive_diagnostics.ArchiveError(
                                       "network/TLS failure", "network-tls")):
                again = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(again["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(again["steps"]["diagnostics"]["generation"], upstream["generation"])
        self.assertEqual(again["steps"]["diagnostics"]["manifest_sha256"],
                         first["steps"]["diagnostics"]["manifest_sha256"])
        self.assertTrue(again["steps"]["diagnostics"]["reused"])
        self.assertEqual(calls, [])

    def test_retry_refuses_tampered_frozen_archive_without_network_or_replacement(self):
        # Локальная целостность: подменённая страница/manifest по frozen-ссылке — отказ без сети,
        # без перезаписи и без подмены поколения; подтверждённая сдача не откатывается.
        import collect_diagnostics as collector
        from pathlib import Path
        page, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, calls = self.patch_vm_transport(directory)
        with patch_get, patch_json:
            first = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            step = first["steps"]["diagnostics"]
            destination = Path(step["destination"])
            page_file = next(p for p in destination.iterdir()
                             if p.name != archive_diagnostics.ARCHIVE_MANIFEST_NAME)
            # подмена страницы
            page_file.write_bytes(b'{"text": "tampered"}')
            collector.publish(page, "larch-01",
                              {name: "replacement\n" for name in collector.SERVICES}, [])
            calls.clear()
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            self.assertEqual(raised.exception.step, "diagnostics")
            self.assertIn("не прошёл сверку", str(raised.exception))
            self.assertEqual(calls, [], "отказ локальный: HTTPS не использовался")
            document = self.document()
            self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHED)
            self.assertEqual(document["steps"]["diagnostics"]["generation"], upstream["generation"])
            self.assertIn("revalidation_error", document["steps"]["diagnostics"])
            self.assertTrue(lab_lifecycle.finish_confirmed(document))
            self.assertEqual(page_file.read_bytes(), b'{"text": "tampered"}', "не перезаписан")
            self.assertEqual(os.listdir(Path(self.config.diagnostics_archive_parent) / "larch-01"),
                             [upstream["generation"]], "новое поколение не архивировалось")

    def test_retry_refuses_frozen_reference_to_tampered_manifest_digest(self):
        # Подмена самого archive manifest при том же поколении расходится с frozen digest.
        from pathlib import Path
        _, directory, upstream = self.setup_real_archiver()
        patch_get, patch_json, calls = self.patch_vm_transport(directory)
        with patch_get, patch_json:
            first = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
            destination = Path(first["steps"]["diagnostics"]["destination"])
            manifest_path = destination / archive_diagnostics.ARCHIVE_MANIFEST_NAME
            document = json.loads(manifest_path.read_text())
            document["evidence_status"] = "complete"
            manifest_path.write_text(json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True)
                                     + "\n")
            calls.clear()
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "diagnostics")
        self.assertEqual(calls, [])
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(self.document()["steps"]["diagnostics"]["generation"], upstream["generation"])

    def test_frozen_assignment_refuses_new_deploy(self):
        self.finished()
        with self.assertRaises(deploy_assignment.DeployError) as raised:
            deploy_assignment.ensure_open(self.config)
        self.assertEqual(raised.exception.step, "lifecycle")

    def test_poll_once_refuses_frozen_without_reading_gitea(self):
        self.finished()
        client = FakeGitea()
        with self.assertRaises(deploy_assignment.DeployError):
            deploy_assignment.poll_once(self.config, client=client, transport=object(),
                                        ssh_binary="ssh")
        self.assertEqual(client.head_calls, 0)

    # --- ошибки шагов не выдают сдачу за успех
    def test_revoke_failure_keeps_frozen_state_and_retry_finishes(self):
        self.deploy_sha(SHA1)
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=FakeGitea(error=gitea_api.GiteaError("boom")),
                                 yc=self.yc())
        self.assertEqual(raised.exception.step, "finish")
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertTrue(document["frozen"])
        self.assertEqual(document["submitted_sha"], SHA2)
        self.assertEqual(document["deployed_sha"], SHA1)
        self.assertIn("revoke", document["problems"][0])
        result = lab_lifecycle.finish(self.config, client=FakeGitea(head_sha=SHA3), yc=self.yc())
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result["submitted_sha"], SHA2)      # повтор не перезаписал сдачу

    def test_vm_stop_failure_is_not_success_but_revoke_still_attempted(self):
        client = FakeGitea()
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=client,
                                 yc=self.yc(code=3, err="yc-vm: stop: состояние неизвестно"))
        self.assertEqual(raised.exception.step, "finish")
        self.assertEqual(client.revoked, 1)                  # доступ кандидата закрывается и при сбое stop
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(document["steps"]["vm"]["exit"], 3)

    def test_partial_revoke_reported(self):
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config,
                                 client=FakeGitea(error=gitea_api.PartialRevokeError("частично", {})),
                                 yc=self.yc())
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)

    def test_entry_stop_failure_reported(self):
        def entry_stop():
            raise install_entry.EntryError("systemctl stop завершился с кодом 1", step="stop")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(),
                                 close=entry_stop)
        self.assertEqual(self.document()["steps"]["entry"]["status"], "failed")

    # --- блокер 3: отсутствие --entry-config не доказывает отсутствие входа
    def test_finish_without_entry_config_verifies_absence(self):
        result = self.finished()
        self.assertEqual(result["steps"]["entry"]["status"], "absent_verified")
        self.assertEqual(self.entry_calls, [["verify_absent", "larch-01"]])

    def test_installed_entry_without_config_fails_finish_and_closes_review(self):
        def entry_present(assignment_id, prefix="/"):
            raise install_entry.EntryError("вход задания установлен (neral-lab-tunnel@larch-01)",
                                           step="stop")
        install_entry.verify_absent = entry_present
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "finish")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(self.document()["steps"]["entry"]["status"], "failed")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    def test_entry_config_path_uses_stop_when_file_exists(self):
        entry_path = os.path.join(self.tmp.name, "entry.json")
        with open(entry_path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(),
                                      entry_config=entry_path)
        self.assertEqual(result["steps"]["entry"]["status"], "stopped")
        self.assertEqual(self.entry_calls, [["stop", entry_path]])

    def test_entry_config_missing_file_still_verifies_absence(self):
        entry_path = os.path.join(self.tmp.name, "missing-entry.json")
        result = lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(),
                                      entry_config=entry_path)
        self.assertEqual(result["steps"]["entry"]["status"], "absent_verified")

    # --- identity входа: чужой --entry-config не останавливает чужие юниты и не завершает сдачу
    def test_finish_refuses_cross_assignment_entry_config(self):
        install_entry.stop = self._install_entry_stop      # настоящий stop сверяет assignment до systemctl
        entry_path = self.write_entry_config("larch-02")
        with mock.patch.object(install_entry, "stop_units") as stop_units:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(),
                                     entry_config=entry_path)
        self.assertEqual(raised.exception.step, "finish")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(self.document()["steps"]["entry"]["status"], "failed")
        stop_units.assert_not_called()
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    def test_finish_refuses_entry_result_of_other_assignment(self):
        def foreign_close():
            self.entry_calls.append(["close", "larch-02"])
            return {"status": "stopped", "assignment_id": "larch-02"}
        with mock.patch.object(install_entry, "stop_units") as stop_units:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(),
                                     close=foreign_close)
        self.assertEqual(raised.exception.step, "finish")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)
        self.assertEqual(self.document()["steps"]["entry"]["status"], "failed")
        stop_units.assert_not_called()
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    # --- блокер 1: review-start только по подтверждённой сдаче, терминальные фазы не откатываются
    def test_review_start_requires_finish_and_does_not_touch_gitea_or_entry(self):
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertEqual(raised.exception.step, "review")
        self.assertEqual(self.yc_calls, [])
        self.finished()
        self.entry_calls.clear()
        result = lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertEqual(self.yc_calls[-1], ["review-start", "larch-01"])
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_REVIEW)
        self.assertEqual(self.entry_calls, [])               # вход/туннель не поднимаются
        self.assertTrue(result["frozen"])

    def test_review_start_refused_after_partial_revoke(self):
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(error=gitea_api.GiteaError("boom")),
                                 yc=self.yc())
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertEqual(raised.exception.step, "review")
        self.assertEqual([call[0] for call in self.yc_calls], ["finish"])

    def test_review_start_refused_after_entry_stop_failure(self):
        def entry_stop():
            raise install_entry.EntryError("systemctl stop завершился с кодом 1", step="stop")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc(), close=entry_stop)
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    def test_review_start_refused_when_confirmation_evidence_missing(self):
        self.finished()
        document = self.document()
        steps = dict(document["steps"])
        steps["entry"] = {"status": "failed"}
        deploy_assignment.write_lifecycle(self.config, dict(document, steps=steps))
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    # --- C1a круг1 defect 2: подтверждённая сдача обязана иметь заархивированный снимок
    def test_finish_confirmed_requires_archived_snapshot(self):
        self.finished()
        document = self.document()
        self.assertTrue(lab_lifecycle.finish_confirmed(document))
        # старый terminal lifecycle без снимка (создан до C1a) не подтверждается и не запускает review
        steps = dict(document["steps"])
        steps.pop("snapshot")
        deploy_assignment.write_lifecycle(self.config, dict(document, steps=steps))
        self.assertFalse(lab_lifecycle.finish_confirmed(self.document()))
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.review_start(self.config, yc=self.yc())
        self.assertNotIn(["review-start", "larch-01"], self.yc_calls)

    def test_finish_confirmed_refuses_foreign_or_mismatched_snapshot(self):
        self.finished()
        base = self.document()
        overrides = (
            {"status": "failed"},
            {"assignment_id": "larch-02"},
            {"commit": SHA1},
            {"manifest_sha256": "не-hex"},
            {"manifest_sha256": "abc"},
            {"destination": ""},
        )
        for override in overrides:
            snapshot = dict(base["steps"]["snapshot"])
            snapshot.update(override)
            steps = dict(base["steps"])
            steps["snapshot"] = snapshot
            self.assertFalse(
                lab_lifecycle.finish_confirmed(dict(base, steps=steps)),
                "не должен подтверждаться снимок: %r" % override)

    def test_review_start_and_destroy_require_snapshot_in_each_live_terminal_phase(self):
        self.finished()
        base = self.document()
        for phase in (lab_lifecycle.PHASE_FINISHED, lab_lifecycle.PHASE_REVIEW):
            for defect in ("missing", "foreign_assignment", "mismatched_commit"):
                for transition in (lab_lifecycle.review_start, lab_lifecycle.destroy):
                    with self.subTest(phase=phase, defect=defect, command=transition.__name__):
                        steps = dict(base["steps"])
                        if defect == "missing":
                            steps.pop("snapshot")
                        else:
                            snapshot = dict(steps["snapshot"])
                            if defect == "foreign_assignment":
                                snapshot["assignment_id"] = "larch-02"
                            else:
                                snapshot["commit"] = SHA1
                            steps["snapshot"] = snapshot
                        document = dict(base, phase=phase, steps=steps)
                        deploy_assignment.write_lifecycle(self.config, document)
                        self.yc_calls.clear()
                        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                            transition(self.config, yc=self.yc())
                        expected_step = "review" if transition == lab_lifecycle.review_start \
                            else "destroy"
                        self.assertEqual(raised.exception.step, expected_step)
                        self.assertEqual(self.yc_calls, [])
                        self.assertEqual(self.document(), document)

    def test_review_start_repeat_and_destroy_keep_confirmed_snapshot(self):
        self.finished()
        snapshot = self.document()["steps"]["snapshot"]
        self.yc_calls.clear()
        for _ in range(2):
            result = lab_lifecycle.review_start(self.config, yc=self.yc())
            self.assertEqual(result["phase"], lab_lifecycle.PHASE_REVIEW)
            self.assertTrue(lab_lifecycle.finish_confirmed(result))
            self.assertEqual(result["steps"]["snapshot"], snapshot)
        destroyed = lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(destroyed["phase"], lab_lifecycle.PHASE_DESTROYED)
        self.assertEqual(destroyed["steps"]["snapshot"], snapshot)
        self.assertEqual(lab_lifecycle.destroy(self.config, yc=self.yc()), destroyed)
        self.assertEqual(self.yc_calls, [["review-start", "larch-01"],
                                         ["review-start", "larch-01"],
                                         ["destroy", "larch-01"]])

    def test_destroyed_without_snapshot_remains_idempotent(self):
        self.finished()
        base = self.document()
        steps = dict(base["steps"])
        steps.pop("snapshot")
        document = dict(base, phase=lab_lifecycle.PHASE_DESTROYED, steps=steps)
        deploy_assignment.write_lifecycle(self.config, document)
        self.yc_calls.clear()
        self.assertEqual(lab_lifecycle.destroy(self.config, yc=self.yc()), document)
        self.assertEqual(self.document(), document)
        self.assertEqual(self.yc_calls, [])

    def test_repeat_finish_from_review_does_not_regress_phase(self):
        self.finished()
        lab_lifecycle.review_start(self.config, yc=self.yc())
        self.yc_calls.clear()
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(raised.exception.step, "finish")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_REVIEW)
        self.assertEqual(self.yc_calls, [])                  # облачные шаги не выполнялись

    def test_repeat_finish_from_destroyed_does_not_regress_phase(self):
        self.finished()
        lab_lifecycle.destroy(self.config, yc=self.yc())
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(), yc=self.yc())
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_DESTROYED)

    def test_destroy_requires_finish_and_keeps_access_closed(self):
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.destroy(self.config, yc=self.yc())
        self.finished()
        result = lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(self.yc_calls[-1], ["destroy", "larch-01"])
        self.assertEqual(result["phase"], lab_lifecycle.PHASE_DESTROYED)
        self.assertNotIn("revoke", [call[0] for call in self.yc_calls])
        again = lab_lifecycle.destroy(self.config, yc=self.yc())   # повтор безопасен
        self.assertEqual(again["phase"], lab_lifecycle.PHASE_DESTROYED)
        self.assertEqual([call[0] for call in self.yc_calls].count("destroy"), 1)

    def test_destroy_refused_from_partial_finish(self):
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(error=gitea_api.GiteaError("boom")),
                                 yc=self.yc())
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.destroy(self.config, yc=self.yc())
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)

    def test_busy_lock_refuses_transition_without_cloud_calls(self):
        fd = deploy_assignment.try_lock(self.config)
        self.assertIsNotNone(fd)
        try:
            for transition in (lambda: lab_lifecycle.finish(self.config, client=FakeGitea(),
                                                            yc=self.yc()),
                               lambda: lab_lifecycle.review_start(self.config, yc=self.yc()),
                               lambda: lab_lifecycle.destroy(self.config, yc=self.yc())):
                with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                    transition()
                self.assertEqual(raised.exception.step, "lock")
        finally:
            deploy_assignment._unlock(fd)
        self.assertEqual(self.yc_calls, [])

    # --- блокер 2: сдача по candidate_deadline без удаления
    def test_deadline_before_due_does_nothing(self):
        self.yc_state(deadline=1000)
        result = lab_lifecycle.deadline(self.config, now=999, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["status"], "not_due")
        self.assertEqual(result["action"], "none")
        self.assertEqual(self.yc_calls, [])
        self.assertIsNone(self.document())

    def test_deadline_due_runs_full_finish_and_never_destroys(self):
        self.deploy_sha(SHA1)
        self.yc_state(deadline=1000)
        result = lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["action"], "finish")
        self.assertEqual(result["status"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual([call[0] for call in self.yc_calls], ["finish"])   # только stop, без delete
        document = self.document()
        self.assertEqual(document["phase"], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(document["steps"]["vm"]["status"], "stopped")
        self.assertEqual(document["steps"]["entry"]["status"], "absent_verified")

    def test_deadline_retries_partial_finish_before_and_after_due(self):
        self.yc_state(deadline=1000)
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.finish(self.config, client=FakeGitea(error=gitea_api.GiteaError("boom")),
                                 yc=self.yc())
        self.yc_calls.clear()
        # начатая сдача доводится и до срока: кандидат уже сдал, доступ должен закрыться
        result = lab_lifecycle.deadline(self.config, now=500, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["action"], "finish")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHED)

    def test_deadline_failure_is_visible_and_repeatable(self):
        self.yc_state(deadline=1000)
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.deadline(self.config, now=1001, client=FakeGitea(),
                                   yc=self.yc(code=2, err="yc-vm: stop: остатки"),
                                   yc_state_dir=self.yc_dir)
        self.assertEqual(raised.exception.step, "deadline")
        self.assertEqual(self.document()["phase"], lab_lifecycle.PHASE_FINISHING)
        result = lab_lifecycle.deadline(self.config, now=1001, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["status"], lab_lifecycle.PHASE_FINISHED)

    def test_deadline_after_finish_or_destroy_does_nothing(self):
        self.yc_state(deadline=1000)
        self.finished()
        self.yc_calls.clear()
        for phase in (lab_lifecycle.PHASE_FINISHED,):
            result = lab_lifecycle.deadline(self.config, now=2000, client=FakeGitea(),
                                            yc=self.yc(), yc_state_dir=self.yc_dir)
            self.assertEqual(result["action"], "none")
            self.assertEqual(result["status"], phase)
        lab_lifecycle.destroy(self.config, yc=self.yc())
        self.yc_calls.clear()
        result = lab_lifecycle.deadline(self.config, now=2000, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["status"], lab_lifecycle.PHASE_DESTROYED)
        self.assertEqual(self.yc_calls, [])

    def test_deadline_state_missing_or_unsafe_fails_closed(self):
        with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
            lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                   yc_state_dir=self.yc_dir)
        self.assertEqual(raised.exception.step, "deadline")
        self.assertEqual(self.yc_calls, [])
        self.yc_state(deadline=1000, mode=0o644)
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                   yc_state_dir=self.yc_dir)
        self.yc_state(deadline="not-a-number")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                   yc_state_dir=self.yc_dir)
        self.yc_state(deadline=1000, lifecycle="legacy")
        with self.assertRaises(lab_lifecycle.LifecycleError):
            lab_lifecycle.deadline(self.config, now=1000, client=FakeGitea(), yc=self.yc(),
                                   yc_state_dir=self.yc_dir)
        self.assertEqual(self.yc_calls, [])

    def test_deadline_busy_lock_is_retried_by_next_tick(self):
        self.yc_state(deadline=int(time.time()) - 1)
        fd = deploy_assignment.try_lock(self.config)
        try:
            with self.assertRaises(lab_lifecycle.LifecycleError) as raised:
                lab_lifecycle.deadline(self.config, client=FakeGitea(), yc=self.yc(),
                                       yc_state_dir=self.yc_dir)
            self.assertEqual(raised.exception.step, "deadline")
        finally:
            deploy_assignment._unlock(fd)
        result = lab_lifecycle.deadline(self.config, client=FakeGitea(), yc=self.yc(),
                                        yc_state_dir=self.yc_dir)
        self.assertEqual(result["status"], lab_lifecycle.PHASE_FINISHED)

    # --- status и безопасность записей
    def test_status_without_finish_is_empty(self):
        self.assertEqual(lab_lifecycle.status(self.config),
                         {"assignment_id": "larch-01", "frozen": False, "phase": None})

    def test_lifecycle_state_is_private_and_not_replaced_by_corrupt_read(self):
        self.finished()
        path = os.path.join(deploy_assignment._assignment_dir(self.config),
                            deploy_assignment.LIFECYCLE_NAME)
        info = os.stat(path)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        with self.assertRaises(deploy_assignment.DeployError):
            deploy_assignment.read_lifecycle(self.config)


if __name__ == "__main__":
    unittest.main()
