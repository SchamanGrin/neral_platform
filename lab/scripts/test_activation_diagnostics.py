"""Synthetic trusted producers only; no Docker, candidate code or network."""
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest import mock

import activation_diagnostics as artifacts
import activate_solution as activation
import collect_diagnostics as collector


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.page = self.state / 'page'
        self.page.mkdir(mode=0o700)

    def attempt(self, sha='a' * 40):
        return artifacts.Attempt(self.state, 'own', sha)

    def producer(self, code, timeout=3):
        return activation._run_platform([sys.executable, '-c', code], dict(os.environ), timeout, 'bi_deploy')

    def test_success_failure_repeat_sha_streams_and_atomic_redaction(self):
        ids = []
        for sha, code in [('a' * 40, 0), ('a' * 40, 1), ('b' * 40, 0)]:
            attempt = self.attempt(sha)
            ids.append(attempt.doc['attempt'])
            rc = self.producer("import os,time; os.write(1,b'TypeScript error\\n'); os.write(2,b'Traceback\\n  '); os.write(2,b'syn'); time.sleep(.02); os.write(2,b'thetic-secret\\nAuthorization: Basic abc\\nhttps://user:pass@host\\n'); raise SystemExit(%d)" % code)
            self.assertEqual(rc, code)
            attempt.finish(bool(code))
        self.assertEqual(len(set(ids)), 3)
        sources = artifacts.read_sources(self.state, 'own')
        manifest = collector.publish(self.page, 'own', sources, ['synthetic-secret'])
        source = manifest['sources']['bi-build']
        self.assertEqual(source['status'], 'ok')
        self.assertEqual(len(source['attempts']), 3)
        text = ''.join((self.page / 'diagnostics' / name).read_text() for name in source['pages'])
        for secret in ('synthetic-secret', 'Basic abc', 'user:pass'):
            self.assertNotIn(secret, text)
        records = [r for name in source['pages'] for r in json.loads((self.page / 'diagnostics' / name).read_text())['records']]
        self.assertEqual({r['stream'] for r in records}, {'stdout', 'stderr'})
        self.assertEqual({r['sha'] for r in records}, {'a' * 40, 'b' * 40})
        self.assertIn('Traceback\n  ', ''.join(r['text'] for r in records))
        directory = self.state / 'activation-diagnostics'
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir()))
        self.assertFalse(any('synthetic-secret' in p.read_text() for p in (self.page / 'diagnostics').iterdir() if p.suffix == '.json'))

    def test_timeout_and_interruption_keep_output_without_semantics_change(self):
        attempt = self.attempt()
        with self.assertRaises(activation.ActivationError):
            self.producer("import os,time; os.write(1,b'before timeout'); time.sleep(10)", .1)
        self.assertEqual(attempt.doc['steps'][0]['outcome'], 'timeout')
        self.assertIn('before timeout', attempt.doc['records'][0]['text'])
        attempt.finish(True)
        attempt = self.attempt()
        with mock.patch.object(activation.select, 'select', side_effect=SystemExit(143)):
            with self.assertRaises(SystemExit):
                self.producer("import time; time.sleep(10)")
        self.assertEqual(attempt.doc['steps'][0]['outcome'], 'interrupted_or_read_failure')
        attempt.finish(True)

    def test_empty_oversized_unsafe_assignment_and_retention(self):
        attempt = self.attempt()
        self.assertEqual(self.producer('pass'), 0)
        attempt.finish(False)
        sources = artifacts.read_sources(self.state, 'own')
        self.assertEqual(sources['bi-build']['records'], [])
        self.assertEqual(sources['bi-build']['attempts'][0]['steps'][0]['exit_code'], 0)
        with self.assertRaises(collector.Refused):
            artifacts.read_sources(self.state, 'other')
        attempt = self.attempt()
        with mock.patch.object(artifacts, 'LIMIT', 10):
            self.assertEqual(self.producer("print('x' * 100)"), 0)
        attempt.finish(False)
        self.assertIn('oversized', [a['capture'] for a in artifacts.read_sources(self.state, 'own')['deploy']['attempts']])
        for i in range(18):
            self.attempt().finish(False)
        self.assertEqual(len(list((self.state / 'activation-diagnostics').iterdir())), 16)
        path = next((self.state / 'activation-diagnostics').iterdir())
        destination = self.state / 'linked'
        path.rename(destination)
        path.symlink_to(destination)
        with self.assertRaises((OSError, collector.Refused)):
            artifacts.read_sources(self.state, 'own')
        path.unlink()
        os.link(destination, path)
        with self.assertRaises(collector.Refused):
            artifacts.read_sources(self.state, 'own')

    def test_sigterm_exit_handler_preserves_unknown_result(self):
        attempt = self.attempt()
        original = signal.signal(signal.SIGTERM, activation._sigterm_to_exit)
        try:
            with mock.patch.object(activation.select, 'select', side_effect=lambda *args: os.kill(os.getpid(), signal.SIGTERM)):
                with self.assertRaises(SystemExit) as caught:
                    self.producer("import time; time.sleep(10)")
            self.assertEqual(caught.exception.code, 143)
        finally:
            signal.signal(signal.SIGTERM, original)
            attempt.finish(True)
        self.assertEqual(attempt.doc['status'], 'failed_or_unknown')
        self.assertEqual(attempt.doc['steps'][0]['outcome'], 'interrupted_or_read_failure')

    def test_start_failure_running_crash_and_atomic_failure(self):
        attempt = self.attempt()
        with self.assertRaises(activation.ActivationError):
            activation._run_platform(['/no/such/fixed/synthetic-command'], {}, 1, 'health')
        self.assertEqual(attempt.doc['steps'][0]['outcome'], 'start_failed')
        self.assertEqual(artifacts.read_sources(self.state, 'own')['deploy']['attempts'][0]['status'], 'running')
        attempt.finish(True, 'health')
        original = (attempt.directory / (attempt.doc['attempt'] + '.json')).read_bytes()
        with mock.patch.object(collector.os, 'replace', side_effect=OSError('synthetic atomic failure')):
            with self.assertRaises(OSError):
                attempt.save()
        self.assertEqual((attempt.directory / (attempt.doc['attempt'] + '.json')).read_bytes(), original)
        self.assertEqual(len(list(attempt.directory.iterdir())), 1)

    def test_private_modes_and_directory_symlink_are_refused(self):
        attempt = self.attempt()
        attempt.finish(False)
        path = attempt.directory / (attempt.doc['attempt'] + '.json')
        path.chmod(0o644)
        with self.assertRaises(collector.Refused):
            artifacts.read_sources(self.state, 'own')
        path.chmod(0o600)
        attempt.directory.chmod(0o755)
        with self.assertRaises(collector.Refused):
            artifacts.read_sources(self.state, 'own')
        attempt.directory.chmod(0o700)
        destination = self.state / 'renamed'
        attempt.directory.rename(destination)
        attempt.directory.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(collector.Refused):
            artifacts.read_sources(self.state, 'own')

    def test_empty_directory_and_read_failure_never_publish_empty_success(self):
        directory = self.state / 'activation-diagnostics'
        directory.mkdir(mode=0o700)
        with self.assertRaisesRegex(collector.Refused, 'unavailable'):
            artifacts.read_sources(self.state, 'own')
        attempt = self.attempt()
        with mock.patch.object(activation.select, 'select', side_effect=OSError('synthetic read failure')):
            with self.assertRaises(OSError):
                self.producer("import time; time.sleep(10)")
        attempt.finish(True)
        self.assertEqual(artifacts.read_sources(self.state, 'own')['deploy']['attempts'][0]['capture'], 'failed')

    def test_failed_write_does_not_change_subprocess_result(self):
        attempt = self.attempt()
        with mock.patch.object(attempt, 'save', side_effect=OSError('synthetic')):
            self.assertEqual(self.producer("print('hello')"), 0)
        self.assertEqual(attempt.doc['capture'], 'failed')
        attempt.finish(False)
        self.assertEqual(artifacts.read_sources(self.state, 'own')['deploy']['attempts'][0]['capture'], 'failed')


    def test_nul_raw_limit_readback_and_serialized_overflow_small_failure(self):
        attempt = self.attempt()
        pipe = attempt.step('bi_deploy')
        pipe.feed('stdout', b'\0' * artifacts.LIMIT)
        pipe.finish('exited', 0)
        attempt.finish(False)
        path = attempt.directory / (attempt.doc['attempt'] + '.json')
        self.assertLessEqual(path.stat().st_size, artifacts.SERIALIZED_LIMIT)
        self.assertEqual(artifacts.read_sources(self.state, 'own')['deploy']['records'][0]['text'], '\0' * artifacts.LIMIT)
        attempt = self.attempt('b' * 40)
        with mock.patch.object(artifacts, 'SERIALIZED_LIMIT', 2048):
            pipe = attempt.step('bi_deploy')
            pipe.feed('stdout', b'\0' * 1000)
            pipe.finish('exited', 0)
            attempt.finish(False)
        path = attempt.directory / (attempt.doc['attempt'] + '.json')
        self.assertLess(path.stat().st_size, 2048)
        self.assertEqual(json.loads(path.read_text())['capture'], 'oversized')
        for _ in range(artifacts.KEEP + 2):
            self.attempt().finish(False)
        self.assertEqual(len(list(attempt.directory.iterdir())), artifacts.KEEP)

    def test_corrupted_history_recovery_and_full_ambiguous_history_refusal(self):
        attempt = self.attempt()
        attempt.finish(False)
        path = attempt.directory / (attempt.doc['attempt'] + '.json')
        path.write_text('{bad synthetic-secret')
        for _ in range(artifacts.KEEP + 3):
            self.attempt('b' * 40).finish(False)
        sources = artifacts.read_sources(self.state, 'own')
        self.assertTrue(sources['deploy']['partial'])
        self.assertEqual(len(sources['deploy']['history_issues']), 1)
        self.assertTrue(path.exists())
        self.assertNotIn('synthetic-secret', json.dumps(sources))
        self.assertEqual(len(list(attempt.directory.iterdir())), artifacts.KEEP)
        for item in attempt.directory.iterdir():
            item.write_text('{bad')
        before = set(attempt.directory.iterdir())
        with self.assertRaisesRegex(collector.Refused, 'manual recovery'):
            self.attempt()
        self.assertEqual(set(attempt.directory.iterdir()), before)

    def test_constructor_refuses_foreign_links_and_failed_init_without_marker(self):
        attempt = self.attempt()
        attempt.finish(False)
        path = attempt.directory / (attempt.doc['attempt'] + '.json')
        doc = json.loads(path.read_text())
        doc['assignment'] = 'other'
        path.write_text(json.dumps(doc))
        before = path.read_bytes()
        with self.assertRaisesRegex(collector.Refused, 'attribution'):
            self.attempt()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(list(attempt.directory.iterdir())), 1)
        doc['assignment'] = 'own'
        path.write_text(json.dumps(doc))
        with mock.patch.object(artifacts, 'write_atomic', side_effect=OSError('synthetic')):
            with self.assertRaises(OSError):
                self.attempt()
        self.assertEqual(len(list(attempt.directory.iterdir())), 1)
        destination = self.state / 'linked'
        path.rename(destination)
        path.symlink_to(destination)
        with self.assertRaises(collector.Refused):
            self.attempt()
        self.assertTrue(path.is_symlink())


if __name__ == '__main__':
    unittest.main()
