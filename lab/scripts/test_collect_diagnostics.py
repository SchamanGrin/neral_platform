"""Synthetic snapshots only: no Docker, sockets, secrets or candidate execution."""
import importlib.util
import datetime as dt
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock

import collect_diagnostics as collector

TEMPLATE = Path(__file__).resolve().parents[1] / "template/larch_valley"
spec = importlib.util.spec_from_file_location("bootstrap", TEMPLATE / "bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
previous_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    spec.loader.exec_module(bootstrap)
finally:
    sys.dont_write_bytecode = previous_bytecode
sys.modules.setdefault("bootstrap", bootstrap)
spec = importlib.util.spec_from_file_location("candidate_logs", TEMPLATE / "logs.py")
client = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
try:
    spec.loader.exec_module(client)
finally:
    sys.dont_write_bytecode = previous_bytecode


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.page = self.state / "page"
        self.page.mkdir(mode=0o700)
        self.socket = mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network"))
        self.socket.start()
        self.addCleanup(self.socket.stop)

    def private(self, path, text):
        path.write_text(text)
        path.chmod(0o600)

    def binding(self):
        self.private(self.state / "diagnostics-binding.json", json.dumps({"assignment": "own", "project": "own-project"}))
        self.private(self.state / "secret.env", "POSTGRES_PASSWORD='synthetic-db'\nAIRFLOW_FERNET_KEY='synthetic-fernet'\n")
        self.private(self.state / "page-password", "synthetic-page\n")
        self.private(self.page / "candidate-credentials.json", json.dumps({"GITEA_PASSWORD": "synthetic-gitea"}))

    def publish(self, sources=None):
        return collector.publish(self.page, "own", sources or {"bi": "Traceback\n  failure\nSQL error\n"}, ["synthetic-db"])

    def test_activation_sha_client_selection_and_controller_gap(self):
        import activation_diagnostics
        for sha in ('a' * 40, 'b' * 40):
            attempt = activation_diagnostics.Attempt(self.state, 'own', sha)
            pipe = attempt.step('bi_deploy')
            pipe.feed('stdout', b'TypeScript error\n')
            pipe.feed('stderr', b'rollback failed\n')
            pipe.finish('exited', 1)
            attempt.finish(True, 'bi_deploy')
        sources = activation_diagnostics.read_sources(self.state, 'own')
        manifest = self.publish(sources)
        self.assertEqual(manifest['sources']['controller-delivery']['status'], 'unavailable')
        def fetch(entry, password, name, ca=None):
            return json.loads((self.page / 'diagnostics' / name).read_text())
        with mock.patch.object(client, 'fetch', side_effect=fetch):
            result = client.read_page('https://example.test', 'not-used', 'own', 'bi-build', sha='b' * 40)
            self.assertEqual({r['sha'] for r in result['records']}, {'b' * 40})
            self.assertEqual({r['stream'] for r in result['records']}, {'stdout', 'stderr'})
            self.assertEqual([a['sha'] for a in result['attempts']], ['b' * 40])
            with self.assertRaises(bootstrap.Refused):
                client.read_page('https://example.test', 'not-used', 'own', 'bi', sha='b' * 40)

    def activation_client_snapshot(self, outputs):
        import activation_diagnostics
        for sha, text in outputs:
            attempt = activation_diagnostics.Attempt(self.state, 'own', sha)
            attempt.doc['provenance'] += '; synthetic SHA ' + sha
            pipe = attempt.step('bi_deploy')
            pipe.feed('stdout', text.encode())
            pipe.finish('exited', 0)
            attempt.finish(False)
        manifest = self.publish(activation_diagnostics.read_sources(self.state, 'own'))
        def fetch(entry, password, name, ca=None):
            if name == 'manifest.json':
                return manifest
            return json.loads((self.page / 'diagnostics' / name).read_text())
        return manifest, fetch

    def test_activation_client_unknown_sha_refused_before_pages_and_cli_nonzero(self):
        import contextlib
        import io
        _, fetch = self.activation_client_snapshot([('a' * 40, 'output\n')])
        with mock.patch.object(client, 'fetch', side_effect=fetch) as reader:
            for service in ('bi-build', 'deploy'):
                reader.reset_mock()
                with self.assertRaisesRegex(bootstrap.Refused, 'SHA unavailable or not retained'):
                    client.read_page('https://example.test', 'unused', 'own', service, sha='b' * 40)
                self.assertEqual(reader.call_count, 1)
            values = {'CLICKHOUSE_URL': 'https://example.test/clickhouse/', 'PAGE_PASSWORD': 'unused'}
            output, errors = io.StringIO(), io.StringIO()
            with mock.patch.object(bootstrap, 'read_env', return_value=values), \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                self.assertEqual(client.main(['--assignment', 'own', '--service', 'bi-build',
                                              '--sha', 'b' * 40]), 1)
            self.assertEqual(output.getvalue(), '')
            self.assertIn('SHA unavailable or not retained', errors.getvalue())

    def test_activation_client_empty_output_and_repeated_sha_metadata_isolation(self):
        import contextlib
        import io
        _, fetch = self.activation_client_snapshot([('a' * 40, 'other\n'), ('b' * 40, ''), ('b' * 40, '')])
        with mock.patch.object(client, 'fetch', side_effect=fetch):
            result = client.read_page('https://example.test', 'unused', 'own', 'deploy', sha='b' * 40)
        self.assertEqual(result['text'], '')
        self.assertIsNone(result['next'])
        self.assertEqual(len(result['attempts']), 2)
        self.assertNotIn('a' * 40, json.dumps(result))
        self.assertEqual({a['sha'] for a in result['attempts']}, {'b' * 40})
        self.assertEqual(len({a['attempt'] for a in result['attempts']}), 2)
        for attempt in result['attempts']:
            self.assertEqual(attempt['steps'][0]['outcome'], 'exited')
            self.assertEqual(attempt['steps'][0]['exit_code'], 0)
            self.assertIn('subprocess pipes', attempt['provenance'])
        values = {'CLICKHOUSE_URL': 'https://example.test/clickhouse/', 'PAGE_PASSWORD': 'unused'}
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(client, 'fetch', side_effect=fetch), \
             mock.patch.object(bootstrap, 'read_env', return_value=values), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(client.main(['--assignment', 'own', '--service', 'deploy',
                                          '--sha', 'b' * 40]), 0)
        self.assertEqual(output.getvalue(), '')
        self.assertNotIn('a' * 40, errors.getvalue())

    def test_activation_client_matching_sha_on_later_page(self):
        manifest, fetch = self.activation_client_snapshot([('a' * 40, 'other\n'), ('b' * 40, 'selected\n')])
        source = manifest['sources']['bi-build']
        original = fetch('', '', source['pages'][0])['records']
        pages = [manifest['generation'] + '-bi-build-%d.json' % i for i in range(2)]
        source['pages'] = pages
        def paged_fetch(entry, password, name, ca=None):
            if name in ('manifest.json', manifest['generation'] + '-manifest.json'):
                return manifest
            records = [r for r in original if r['sha'] == ('a' if name == pages[0] else 'b') * 40]
            return {'text': ''.join(r['text'] for r in records), 'records': records}
        with mock.patch.object(client, 'fetch', side_effect=paged_fetch):
            first = client.read_page('https://example.test', 'unused', 'own', 'bi-build', sha='b' * 40)
            self.assertEqual(first['text'], '')
            self.assertIsNotNone(first['next'])
            second = client.read_page('https://example.test', 'unused', 'own', 'bi-build',
                                      cursor=first['next'], sha='b' * 40)
        self.assertEqual(second['text'], 'selected\n')
        self.assertIsNone(second['next'])
        self.assertEqual(first['attempts'], second['attempts'])
        self.assertEqual({a['sha'] for a in first['attempts']}, {'b' * 40})

    def test_activation_bad_attempt_isolation_same_sha_partial_cli_and_unknown_sha(self):
        import activation_diagnostics as artifacts
        import contextlib
        import io
        for problem in ('oversized', 'failed', 'running', 'interrupted'):
            with self.subTest(problem=problem):
                directory = self.state / 'activation-diagnostics'
                if directory.exists():
                    for path in directory.iterdir():
                        path.unlink()
                bad = artifacts.Attempt(self.state, 'own', 'a' * 40)
                if problem in ('oversized', 'failed'):
                    bad.doc['capture'] = problem
                if problem == 'interrupted':
                    pipe = bad.step('bi_deploy')
                    pipe.feed('stdout', b'before interruption\n')
                    pipe.finish('interrupted_or_read_failure')
                bad.finish(True)
                if problem == 'running':
                    bad.doc['status'] = 'running'
                    del bad.doc['finished_at']
                    bad.save()
                for sha in ('a' * 40, 'b' * 40):
                    good = artifacts.Attempt(self.state, 'own', sha)
                    pipe = good.step('bi_deploy')
                    pipe.feed('stdout', b'healthy synthetic-db\n')
                    pipe.finish('exited', 0)
                    good.finish(False)
                manifest = self.publish(artifacts.read_sources(self.state, 'own'))
                self.assertTrue(manifest['sources']['deploy']['partial'])
                def fetch(entry, password, name, ca=None):
                    return json.loads((self.page / 'diagnostics' / name).read_text())
                with mock.patch.object(client, 'fetch', side_effect=fetch):
                    for service in ('deploy', 'bi-build'):
                        clean = client.read_page('https://example.test', 'unused', 'own', service, sha='b' * 40)
                        self.assertFalse(clean['partial'])
                        self.assertIn('healthy', clean['text'])
                        self.assertNotIn('synthetic-db', json.dumps(clean))
                        partial = client.read_page('https://example.test', 'unused', 'own', service, sha='a' * 40)
                        self.assertTrue(partial['partial'])
                        self.assertIn('healthy', partial['text'])
                        self.assertEqual(len(partial['attempts']), 2)
                        with self.assertRaisesRegex(bootstrap.Refused, 'SHA unavailable'):
                            client.read_page('https://example.test', 'unused', 'own', service, sha='c' * 40)
                    values = {'CLICKHOUSE_URL': 'https://example.test/clickhouse/', 'PAGE_PASSWORD': 'unused'}
                    with mock.patch.object(bootstrap, 'read_env', return_value=values), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(client.main(['--assignment', 'own', '--service', 'deploy', '--sha', 'a' * 40]), 2)
                        self.assertEqual(client.main(['--assignment', 'own', '--service', 'deploy', '--sha', 'b' * 40]), 0)

    def test_activation_only_failed_sha_is_partial_not_empty_success(self):
        import activation_diagnostics as artifacts
        bad = artifacts.Attempt(self.state, 'own', 'a' * 40)
        bad.doc['capture'] = 'oversized'
        bad.doc['provenance'] += ' synthetic-db'
        bad.finish(False)
        manifest = self.publish(artifacts.read_sources(self.state, 'own'))
        def fetch(entry, password, name, ca=None):
            return json.loads((self.page / 'diagnostics' / name).read_text())
        with mock.patch.object(client, 'fetch', side_effect=fetch):
            result = client.read_page('https://example.test', 'unused', 'own', 'deploy', sha='a' * 40)
        self.assertTrue(result['partial'])
        self.assertEqual(result['text'], '')
        self.assertEqual(result['attempts'][0]['capture'], 'oversized')
        self.assertNotIn('synthetic-db', json.dumps(result))

    def test_activation_client_malformed_attempts_fail_closed(self):
        manifest, fetch = self.activation_client_snapshot([('a' * 40, 'output\n')])
        source = manifest['sources']['deploy']
        valid = source['attempts'][0]
        malformed = [None, {}, 'bad', [None], [{}], [dict(valid, sha=None)],
                     [dict(valid, attempt='../bad')], [dict(valid, assignment='other')],
                     [dict(valid, steps=None)], [dict(valid, steps=[None])],
                     [dict(valid, provenance=[])], [dict(valid, status='invalid')],
                     [dict(valid, capture='invalid')], [dict(valid, started_at='invalid')],
                     [dict(valid, steps=[dict(valid['steps'][0], outcome=None)])],
                     [dict(valid, steps=[dict(valid['steps'][0], exit_code='0')])], [valid, valid]]
        with mock.patch.object(client, 'fetch', side_effect=fetch) as reader:
            for attempts in malformed:
                with self.subTest(attempts=attempts):
                    source['attempts'] = attempts
                    reader.reset_mock()
                    for sha in ('a' * 40, None):
                        reader.reset_mock()
                        with self.assertRaisesRegex(bootstrap.Refused, 'Invalid activation attempts'):
                            client.read_page('https://example.test', 'unused', 'own', 'deploy', sha=sha)
                        self.assertEqual(reader.call_count, 1)
            del source['attempts']
            with self.assertRaisesRegex(bootstrap.Refused, 'Invalid activation attempts'):
                client.read_page('https://example.test', 'unused', 'own', 'deploy', sha='a' * 40)

    def test_docker_over_8mib_lossless_long_line_and_atomic_refresh(self):
        raw = '2026-01-01T00:00:00Z ' + 'x' * (9 * 1024 * 1024) + '\nTraceback\n  final\n'
        manifest = self.publish({'bi': raw})
        source = manifest['sources']['bi']
        self.assertEqual(source['status'], 'ok')
        self.assertEqual(source['bounds']['capture_bytes'], 64 * 1024 * 1024)
        texts = []
        for name in source['pages']:
            path = self.page / 'diagnostics' / name
            self.assertLessEqual(path.stat().st_size, collector.HTTP_PAGE_LIMIT)
            payload = json.loads(path.read_text())
            texts.append(payload['text'])
            self.assertTrue(all(r['timestamp'] == '2026-01-01T00:00:00+00:00'
                                for r in payload['records']))
        self.assertEqual(''.join(texts), raw)
        old = source['pages'][0]
        refreshed = self.publish({'bi': 'new snapshot'})
        self.assertNotEqual(refreshed['generation'], manifest['generation'])
        # Previous generation is retained for the read window so in-flight pagination survives.
        self.assertTrue((self.page / 'diagnostics' / old).exists())
        self.assertTrue((self.page / 'diagnostics' / (manifest['generation'] + '-manifest.json')).exists())

    def test_docker_many_short_records_over_8mib_and_client_beyond_1024(self):
        line = '2026-01-01T00:00:00Z x\n'
        count = (9 * 1024 * 1024) // len(line)
        manifest = self.publish({'bi': line * count})
        source = manifest['sources']['bi']
        self.assertEqual(source['status'], 'ok')
        seen = 0
        for name in source['pages']:
            payload = json.loads((self.page / 'diagnostics' / name).read_text())
            seen += len(payload['records'])
            self.assertEqual(payload['text'], line * len(payload['records']))
        self.assertEqual(seen, count)
        # Exercise client schema/continuation independently of page packing density.
        names = ['%s-bi-%d.json' % (manifest['generation'], i) for i in range(1026)]
        source['pages'] = names
        def fetch(entry, password, name, ca=None):
            if name in ('manifest.json', manifest['generation'] + '-manifest.json'):
                return manifest
            return {'text': line, 'records': [{'source': 'bi', 'timestamp': '2026-01-01T00:00:00Z', 'text': line}]}
        with mock.patch.object(client, 'fetch', side_effect=fetch):
            result = client.read_page('', '', 'own', 'bi', manifest['generation'] + ':1024',
                                      since='2027-01-01T00:00:00Z')
            self.assertEqual(result['text'], line)
            self.assertFalse(result['period']['applied'])
            self.assertEqual(result['next'], manifest['generation'] + ':1025')
            self.assertEqual(result['source_bounds']['capture_bytes'], collector.DOCKER_LIMIT)

    def test_docker_redaction_before_page_chunks_and_long_headers(self):
        raw = ('x' * (collector.PAGE_BYTES // 4 - 3) + 'synthetic-db\n'
               + 'Authorization: Bearer ' + 'a' * (3 * collector.PAGE_BYTES) + '\n'
               + 'https://user:password@example.test\n2026-01-01T00:00:00Z traceback\n  continuation\n')
        result = self.publish({'bi': raw})
        text = ''.join(json.loads((self.page / 'diagnostics' / n).read_text())['text']
                       for n in result['sources']['bi']['pages'])
        self.assertEqual(text, collector.redact(raw, ['synthetic-db']))
        self.assertNotIn('synthetic-db', text)
        self.assertNotIn('user:password', text)
        self.assertTrue(result['sources']['bi']['redacted'])

    def test_docker_capture_serialized_page_and_generation_overflow_no_partial_success(self):
        for setting, limit in [('DOCKER_LIMIT', 100), ('DOCKER_OUTPUT_LIMIT', 100),
                               ('DOCKER_MAX_PAGES', 1), ('GENERATION_LIMIT', 100),
                               ('HTTP_PAGE_LIMIT', 100)]:
            with self.subTest(setting=setting), mock.patch.object(collector, setting, limit):
                result = self.publish({'bi': 'x' * (collector.PAGE_BYTES * 3)})
                self.assertEqual(result['sources']['bi']['status'], 'oversized')
                self.assertEqual(result['sources']['bi']['pages'], [])
                self.assertEqual(list((self.page / 'diagnostics').glob(result['generation'] + '-bi-*.json')), [])
        with mock.patch.object(collector, 'DOCKER_REDACTED_LIMIT', 100):
            result = collector.publish(self.page, 'own', {'bi': 's' * 50}, ['s'])
            self.assertEqual(result['sources']['bi']['status'], 'oversized')
        # Global output budget includes preceding successful sources.
        with mock.patch.object(collector, 'GENERATION_LIMIT', 600):
            result = self.publish({'bi': 'x' * 200, 'clickhouse': 'x' * 200})
            self.assertEqual(result['sources']['clickhouse']['status'], 'ok')
            self.assertEqual(result['sources']['bi']['status'], 'oversized')

    def test_docker_reader_uses_separate_bound_and_sources_are_lazy(self):
        with mock.patch.object(collector, 'container_info', return_value=('a' * 12, {})), \
             mock.patch.object(collector, 'run_bounded') as run:
            collector.docker_source('own-project', 'bi', run)
            run.assert_called_once_with(['docker', 'logs', '--timestamps', 'a' * 12], limit=collector.DOCKER_LIMIT)
        self.binding()
        with mock.patch.object(collector, 'docker_source') as read, \
             mock.patch.object(collector, 'task_source', return_value=[]), \
             mock.patch.object(collector, 'query_source', return_value=[]), \
             mock.patch.object(collector, 'publish') as publish:
            collector.collect(self.state, 'own', 'own-project')
            read.assert_not_called()
            self.assertTrue(all(callable(publish.call_args.args[2][s]) for s in collector.SERVICES))

    def test_docker_manifest_capacity_and_page_count_bound(self):
        manifest = self.publish({'bi': ''})
        generation = manifest['generation']
        for source in collector.SERVICES:
            manifest['sources'][source] = dict(manifest['sources']['bi'], pages=[
                '%s-%s-%d.json' % (generation, source, i) for i in range(collector.DOCKER_MAX_PAGES)])
        # Include the four unchanged source page lists in the HTTP capacity calculation.
        for source in ('airflow-task', 'clickhouse-query', 'bi-build', 'deploy'):
            manifest['sources'][source]['pages'] = [
                '%s-%s-%d.json' % (generation, source, i) for i in range(1024)]
        self.assertLess(len(json.dumps(manifest).encode()), client.MANIFEST_LIMIT)
        manifest['sources']['bi']['pages'].append(generation + '-bi-8192.json')
        with mock.patch.object(client, 'fetch', return_value=manifest):
            with self.assertRaisesRegex(bootstrap.Refused, 'Invalid snapshot pages'):
                client.read_page('', '', 'own', 'bi')
        self.assertEqual(self.publish({'bi': {'failure': 'oversized'}})['sources']['bi']['bounds']['capture_bytes'],
                         collector.DOCKER_LIMIT)

    def test_docker_unicode_controls_and_large_trusted_pipe(self):
        command = [sys.executable, '-c',
                   "import os; os.write(1,b'x'*(9*1024*1024));os.write(2,b'\\nerror\\xff\\n')"]
        text = collector.run_bounded(command, limit=collector.DOCKER_LIMIT)
        self.assertEqual(len(text), 9 * 1024 * 1024 + 8)
        self.assertTrue(text.endswith('error\ufffd\n'))
        raw = '2026-01-01T00:00:00Z ' + ('\x00\U0001f600\n' * 20000)
        manifest = self.publish({'bi': raw})
        self.assertEqual(manifest['sources']['bi']['status'], 'ok')
        recovered = []
        for name in manifest['sources']['bi']['pages']:
            data = (self.page / 'diagnostics' / name).read_bytes()
            self.assertLessEqual(len(data), collector.HTTP_PAGE_LIMIT)
            recovered.append(json.loads(data)['text'])
        self.assertEqual(''.join(recovered), raw)
        self.assertIn('\\u0000', client.safe_terminal(raw))

    def test_docker_publication_failure_removes_unpublished_pages(self):
        previous = self.publish({'bi': 'old'})
        real = collector.write_atomic
        def fail(directory, name, data):
            if name.endswith('-bi-1.json'):
                raise OSError('synthetic disk failure')
            return real(directory, name, data)
        with mock.patch.object(collector, 'write_atomic', side_effect=fail):
            with self.assertRaises(OSError):
                self.publish({'bi': 'x' * (collector.PAGE_BYTES * 3)})
        directory = self.page / 'diagnostics'
        self.assertEqual(json.loads((directory / 'manifest.json').read_text()), previous)
        self.assertTrue(all(p.name.startswith(previous['generation']) for p in directory.glob('*-bi-*.json')))

    def test_bounded_pipe_strict_spool_overflow_timeout_and_failure(self):
        with tempfile.TemporaryFile() as spool, \
             mock.patch.object(collector.tempfile, 'TemporaryFile', return_value=spool):
            with self.assertRaisesRegex(collector.Refused, 'oversized'):
                collector.run_bounded([sys.executable, '-c', "import sys; sys.stdout.write('x'*200000)"], limit=100)
            # File has been closed by the context manager even on overflow.
            self.assertTrue(spool.closed)
        with self.assertRaisesRegex(collector.Refused, 'command failed'):
            collector.run_bounded([sys.executable, '-c', "import sys; print('error',file=sys.stderr);sys.exit(1)"])
        import time
        clock = time.monotonic
        with mock.patch.object(time, 'monotonic', side_effect=[clock(), clock() + 31]):
            with self.assertRaisesRegex(collector.Refused, 'timeout'):
                collector.run_bounded([sys.executable, '-c', 'import time; time.sleep(2)'])

    def test_bounded_subprocess_captures_both_streams_and_refuses_oversized(self):
        text = collector.run_bounded([sys.executable, "-c", "import sys; print('stdout'); print('stderr', file=sys.stderr)"])
        self.assertIn("stdout", text)
        self.assertIn("stderr", text)
        with mock.patch.object(collector, "LIMIT", 100):
            with self.assertRaises(collector.Refused):
                collector.run_bounded([sys.executable, "-c", "print('x' * 200)"])

    def test_known_secret_values_headers_and_url_credentials(self):
        self.binding()
        secrets = collector.secrets_from(self.state, self.page)
        raw = ("synthetic-db synthetic-fernet synthetic-page synthetic-gitea\n"
               "Authorization: Bearer synthetic-auth\nProxy-Authorization: Basic other\n"
               "Cookie: sid=token\nX-ClickHouse-Key: other-key\n"
               "postgresql://user:password@postgres/db")
        cleaned = collector.redact(raw, secrets)
        for value in ("synthetic-db", "synthetic-fernet", "synthetic-page", "synthetic-gitea",
                      "synthetic-auth", "Basic other", "sid=token", "other-key", "user:password"):
            self.assertNotIn(value, cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_pagination_lossless_multiline_redaction(self):
        raw = ("Traceback\nSQL error: synthetic-db\n" * 4000) + "Authorization: Basic token\nhttps://user:pass@example.invalid/x\n"
        manifest = self.publish({"bi": raw})
        names = manifest["sources"]["bi"]["pages"]
        self.assertGreater(len(names), 1)
        result = "".join(json.loads((self.page / "diagnostics" / name).read_text())["text"] for name in names)
        self.assertEqual(result, collector.redact(raw, ["synthetic-db"]))
        for secret in ("synthetic-db", "Basic token", "user:pass"):
            self.assertNotIn(secret, result)
        for file in (self.page / "diagnostics").iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(manifest["sources"]["bi"]["redacted"])

    def test_empty_failure_oversized_and_unavailable_differ(self):
        with mock.patch.object(collector, "DOCKER_LIMIT", 100):
            result = self.publish({"bi": "", "clickhouse": "x" * 101})
        self.assertEqual(result["sources"]["bi"]["status"], "ok")
        self.assertTrue(result["sources"]["bi"]["empty"])
        self.assertEqual(result["sources"]["clickhouse"]["status"], "oversized")
        self.assertEqual(result["sources"]["airflow-scheduler"]["status"], "failed")
        self.assertEqual(result["sources"]["airflow-task"]["status"], "failed")
        self.assertIn("lost", result["gap"])
        self.assertEqual(result["stale_after_seconds"], 120)

    def test_atomic_manifest_failure_keeps_old_generation(self):
        self.publish()
        path = self.page / "diagnostics/manifest.json"
        old = path.read_bytes()
        real = os.replace
        def fail_manifest(src, dst):
            if Path(dst).name == "manifest.json":
                raise OSError("synthetic failure")
            return real(src, dst)
        with mock.patch.object(collector.os, "replace", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                self.publish({"bi": "new"})
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(list((self.page / "diagnostics").glob(".diagnostics-*")))
        previous = json.loads(old)['generation']
        self.assertTrue(all(p.name.startswith(previous) for p in
                            (self.page / 'diagnostics').glob('*-bi-*.json')))

    def test_refresh_retains_previous_generation_and_removes_expired_only(self):
        first = self.publish()
        second = self.publish()
        self.assertNotEqual(first["generation"], second["generation"])
        # Within the read window the previous generation is still readable.
        self.assertTrue((self.page / "diagnostics" / first["sources"]["bi"]["pages"][0]).exists())
        self.assertTrue((self.page / "diagnostics" / (first["generation"] + "-manifest.json")).exists())
        self.assertEqual(set(second["retained_generations"]), {second["generation"], first["generation"]})

    def test_private_symlink_hardlink_and_oversized_refused(self):
        path = self.state / "file"
        self.private(path, "data")
        link = self.state / "link"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            collector.read_private(link)
        os.link(path, self.state / "hard")
        with self.assertRaises(collector.Refused):
            collector.read_private(path)
        with self.assertRaises(collector.Refused):
            collector.read_private(path, 1)

    def test_collect_binding_and_all_fixed_services(self):
        self.binding()
        with mock.patch.object(collector, "docker_source", return_value="synthetic-db\n") as source:
            result = collector.collect(self.state, "own", "own-project")
        self.assertEqual(source.call_count, 4)
        self.assertEqual(set(c[0][1] for c in source.call_args_list), set(collector.SERVICES))
        for service in collector.SERVICES:
            self.assertEqual(result["sources"][service]["status"], "ok")
        with mock.patch.object(collector, "docker_source") as source:
            with self.assertRaises(collector.Refused):
                collector.collect(self.state, "other", "own-project")
            source.assert_not_called()
        with self.assertRaises(collector.Refused):
            collector.collect(self.state, "../own", "own-project")

    def test_inspect_ownership_and_no_dynamic_selectors(self):
        calls = []
        def run(command):
            calls.append(command)
            if command[1] == "ps":
                return "a" * 64
            if command[1] == "inspect":
                return json.dumps([{"Config": {"Labels": {"com.docker.compose.project": "foreign", "com.docker.compose.service": "bi"}},
                                    "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}}}])
            self.fail("must not read foreign logs")
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "bi", run)
        self.assertEqual(len(calls), 2)

    def test_docker_logs_fixed_command_and_retention_mismatch(self):
        info = {"Config": {"Labels": {"com.docker.compose.project": "own-project", "com.docker.compose.service": "bi"}},
                "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}}}
        calls = []
        def run(command):
            calls.append(command)
            if command[1] == "ps":
                return "a" * 64
            if command[1] == "inspect":
                return json.dumps([info])
            return "timestamp API error\\n"
        self.assertIn("API error", collector.docker_source("own-project", "bi", run))
        self.assertEqual(calls[-1], ["docker", "logs", "--timestamps", "a" * 64])
        info["HostConfig"]["LogConfig"]["Type"] = "journald"
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "bi", run)
        with self.assertRaises(collector.Refused):
            collector.docker_source("own-project", "foreign", run)

    def fetch_snapshot(self, entry, password, name, ca=None):
        try:
            return json.loads((self.page / "diagnostics" / name).read_text())
        except FileNotFoundError:
            raise bootstrap.Refused("Snapshot unavailable or cursor expired") from None

    def test_client_continuation_terminal_controls_wrong_assignment(self):
        self.publish({"bi": "line\n\x1b[31m\r\x00" * 3000})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            first = client.read_page("https://example.invalid", "secret", "own", "bi")
            self.assertIsNotNone(first["next"])
            second = client.read_page("https://example.invalid", "secret", "own", "bi", first["next"])
            self.assertIn("line", second["text"])
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "wrong", "bi")
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "bi", "../bad")
            with self.assertRaises(bootstrap.Refused):
                client.read_page("https://example.invalid", "secret", "own", "airflow-task")
            filtered = client.read_page("https://example.invalid", "secret", "own", "bi", since="2020-01-01T00:00:00Z")
            self.assertEqual(filtered["text"], first["text"])
        text = client.safe_terminal(first["text"])
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\r", text)
        self.assertNotIn("\x00", text)

    def test_client_stale_snapshot_stays_readable_in_window(self):
        first = collector.publish(self.page, "own", {"bi": "data"}, [], now="2000-01-01T00:00:00+00:00")
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            self.assertTrue(client.read_page("https://example.invalid", "secret", "own", "bi")["stale"])
        # A superseded stale snapshot still gets a read window, so its cursor keeps working.
        self.publish()
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            self.assertIn("data", client.read_page("https://example.invalid", "secret", "own", "bi",
                                                    first["generation"] + ":0")["text"])

    def test_no_secret_stdout_and_source_failure_exit_code(self):
        import contextlib
        import io
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(collector, "collect", return_value=self.publish()), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = collector.main(["--state", str(self.state), "--assignment", "own", "--project", "own-project"])
        self.assertEqual(code, 3)
        with mock.patch.object(collector, "collect", side_effect=OSError("synthetic-secret")), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = collector.main(["--state", str(self.state), "--assignment", "own", "--project", "own-project"])
        self.assertEqual(code, 1)
        self.assertNotIn("synthetic-secret", output.getvalue() + errors.getvalue())

    def test_client_exit_codes_no_raw_errors(self):
        import contextlib
        import io
        values = {key: "synthetic-secret" for key in bootstrap.LOCAL_FIELDS}
        values["CLICKHOUSE_URL"] = "https://example.invalid/clickhouse/"
        result = {"text": "failure\x1b[31m\n", "stale": False, "next": None}
        for stale, expected in ((False, 0), (True, 2)):
            output, errors = io.StringIO(), io.StringIO()
            result["stale"] = stale
            with mock.patch.object(bootstrap, "read_env", return_value=values), mock.patch.object(client, "read_page", return_value=result), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                self.assertEqual(client.main(["--assignment", "own", "--service", "bi"]), expected)
            self.assertNotIn("\x1b", output.getvalue())
            self.assertIn("untrusted", errors.getvalue())
            self.assertNotIn("synthetic-secret", output.getvalue() + errors.getvalue())
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(bootstrap, "read_env", side_effect=OSError("synthetic-secret")), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(client.main(["--assignment", "own", "--service", "bi"]), 1)
        self.assertNotIn("synthetic-secret", errors.getvalue())
        self.assertEqual(output.getvalue(), "")

    def test_output_directory_symlink_and_lock_symlink_refused(self):
        target = self.state / "other"
        target.mkdir(mode=0o700)
        (self.page / "diagnostics").symlink_to(target, target_is_directory=True)
        with self.assertRaises(collector.Refused):
            self.publish()
        (self.page / "diagnostics").unlink()
        directory = self.page / "diagnostics"
        directory.mkdir(mode=0o700)
        (directory / ".lock").symlink_to(self.state / "secret.env")
        with self.assertRaises(OSError):
            self.publish()
        self.assertFalse((directory / "manifest.json").exists())

    def test_client_fetch_tls_redirect_auth_and_size(self):
        import urllib.error
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers.get_content_type.return_value = "application/json"
        response.read.return_value = b'{"text":"ok"}'
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(client.ssl, "create_default_context") as tls, mock.patch.object(client.urllib.request, "build_opener", return_value=opener) as build:
            self.assertEqual(client.fetch("https://example.invalid", "secret", "manifest.json", "synthetic-ca"), {"text": "ok"})
            tls.assert_called_once_with(cafile="synthetic-ca")
            self.assertTrue(any(isinstance(handler, bootstrap.NoRedirect) for handler in build.call_args.args))
            request = opener.open.call_args.args[0]
            self.assertNotIn("secret", request.full_url)
            self.assertTrue(request.get_header("Authorization").startswith("Basic "))
            response.read.assert_called_with(client.MANIFEST_LIMIT + 1)
            client.fetch("https://example.invalid", "secret", "a" * 32 + "-manifest.json")
            response.read.assert_called_with(client.MANIFEST_LIMIT + 1)
            response.read.return_value = json.dumps({'padding': 'x' * client.LIMIT}).encode()
            client.fetch("https://example.invalid", "secret", "manifest.json")
            response.read.return_value = b"x" * (client.LIMIT + 1)
            with self.assertRaises(bootstrap.Refused):
                client.fetch("https://example.invalid", "secret", "a" * 32 + "-bi-0.json")
            response.read.return_value = b"x" * (client.MANIFEST_LIMIT + 1)
            with self.assertRaises(bootstrap.Refused):
                client.fetch("https://example.invalid", "secret", "manifest.json")
            opener.open.side_effect = urllib.error.HTTPError("url", 401, "secret", {}, None)
            with self.assertRaises(bootstrap.Refused) as exc:
                client.fetch("https://example.invalid", "secret", "manifest.json")
            self.assertNotIn("secret", str(exc.exception))
        with self.assertRaises(bootstrap.Refused):
            bootstrap.NoRedirect().redirect_request(None, None, 302, "", {}, "https://foreign.invalid")
        with self.assertRaises(bootstrap.Refused):
            client.fetch("https://example.invalid", "secret", "../secret.env")

    def source_runner(self, service, root=None, query=""):
        info = {"Config": {"Labels": {"com.docker.compose.project": "own-project",
                "com.docker.compose.service": service}},
                "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}},
                "Mounts": [{"Type": "volume", "Name": "own-project_airflow-logs",
                    "Destination": "/opt/airflow/logs", "Source": str(root)}]}
        volume = {"Name": "own-project_airflow-logs", "Driver": "local", "Options": None,
                  "Labels": {"com.docker.compose.project": "own-project", "com.docker.compose.volume": "airflow-logs"},
                  "Mountpoint": str(root)}
        calls = []
        def run(command):
            calls.append(command)
            if command[1] == "ps":
                return "a" * 64
            if command[1] == "inspect":
                return json.dumps([info])
            if command[1:3] == ["volume", "inspect"]:
                return json.dumps([volume])
            if command[1] == "exec":
                return query
            self.fail("unexpected source command")
        return run, info, volume, calls

    def test_task_hierarchy_multiline_file_metadata_and_utc(self):
        root = self.state / "volume"
        path = root / "dag_id=own/run_id=scheduled/task_id=test/attempt=1.log"
        path.parent.mkdir(parents=True)
        path.write_text("undated prefix\n[2026-12-09, 10:00:00 UTC] error\nTraceback\n  failure synthetic-db\n"
                        "[2026-12-09T11:00:00+00:00] recovered\n")
        run, _, _, calls = self.source_runner("airflow-scheduler", root)
        scheduler = root / "scheduler"
        scheduler.mkdir()
        (scheduler / "latest").symlink_to(self.state / "outside")
        (root / "dag_processor_manager").symlink_to(self.state / "outside")
        records = collector.task_source("own-project", run)
        self.assertEqual(len(records), 3)
        self.assertIsNone(records[0]["timestamp"])
        self.assertEqual(records[1]["timestamp"], "2026-12-09T10:00:00+00:00")
        self.assertIn("Traceback\n  failure", records[1]["text"])
        self.assertEqual(records[1]["file"], str(path.relative_to(root)))
        self.assertFalse(any(c[1] == "exec" for c in calls))
        manifest = self.publish({"airflow-task": records})
        self.assertEqual(manifest["sources"]["airflow-task"]["status"], "ok")
        self.assertEqual(set(manifest["sources"]["airflow-task"]["excluded"]), {"scheduler", "dag_processor_manager"})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            result = client.read_page("https://example.invalid", "secret", "own", "airflow-task",
                                     since="2026-12-09T12:00:00+02:00", until="2026-12-09T10:30:00Z")
        self.assertIn("undated prefix", result["text"])
        self.assertIn("Traceback", result["text"])
        self.assertNotIn("recovered", result["text"])
        self.assertNotIn("synthetic-db", result["text"])
        self.assertIn("deletion/rotation", result["source_retention"])

    def test_task_refuses_unsafe_entries_mounts_and_limits(self):
        root = self.state / "volume"
        root.mkdir()
        run, info, volume, _ = self.source_runner("airflow-scheduler", root)
        dag = root / "dag_id=own"
        dag.mkdir()
        for kind in ("symlink", "hardlink", "fifo", "directory_symlink"):
            with self.subTest(kind=kind):
                path = dag / "unsafe"
                if kind in ("symlink", "directory_symlink"):
                    path.symlink_to(self.state if kind == "directory_symlink" else self.state / "outside")
                elif kind == "hardlink":
                    (self.state / "outside").write_text("no read")
                    os.link(self.state / "outside", path)
                else:
                    os.mkfifo(path)
                with self.assertRaises((collector.Refused, OSError)):
                    collector.task_source("own-project", run)
                path.unlink()
        info["Mounts"][0]["Type"] = "bind"
        with self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        info["Mounts"][0]["Type"] = "volume"
        volume["Labels"]["com.docker.compose.project"] = "foreign"
        with self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        volume["Labels"]["com.docker.compose.project"] = "own-project"
        (dag / "big").write_text("x" * 100)
        with mock.patch.object(collector, "LIMIT", 20), self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        (dag / "big").unlink()
        dag.rmdir()
        self.assertEqual(collector.task_source("own-project", run), [])
        (root / "scheduler").symlink_to(self.state / "outside")
        self.assertEqual(collector.task_source("own-project", run), [])
        (root / "unknown-layout").mkdir()
        with self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        (root / "unknown-layout").rmdir()
        moved = self.state / "moved"
        root.rename(moved)
        root.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(OSError):
            collector.task_source("own-project", run)

    def test_task_rotation_depth_and_entry_bounds_fail_closed(self):
        root = self.state / "volume"
        path = root / "dag_id=own/attempt=1.log"
        path.parent.mkdir(parents=True)
        path.write_text("original")
        run, _, _, _ = self.source_runner("airflow-scheduler", root)
        real = collector.os.fstat
        calls = 0
        def changed(fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                path.write_text("rotated larger data")
            return real(fd)
        with mock.patch.object(collector.os, "fstat", side_effect=changed), self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        path.unlink()
        deep = path.parent
        for number in range(17):
            deep = deep / str(number)
        deep.mkdir(parents=True)
        with self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)
        import shutil
        shutil.rmtree(root / "dag_id=own")
        for number in range(4097):
            (root / ("dag_id=%d" % number)).mkdir()
        with self.assertRaises(collector.Refused):
            collector.task_source("own-project", run)

    def test_query_errors_empty_malformed_ownership_and_env_only_password(self):
        row = {"timestamp": "2026-12-09T10:00:00.123456Z", "query_id": "own-query",
               "exception_code": 62, "exception": "Syntax error\n  SQL traceback synthetic-db"}
        run, info, _, calls = self.source_runner("clickhouse", query=json.dumps(row))
        records = collector.query_source("own-project", run)
        self.assertEqual(records[0]["query_id"], "own-query")
        self.assertEqual(records[0]["timestamp"], "2026-12-09T10:00:00.123456+00:00")
        self.assertIn("SQL traceback", records[0]["text"])
        command = calls[-1]
        self.assertIn('export CLICKHOUSE_PASSWORD="$CLICKHOUSE_CANDIDATE_PASSWORD"', command[5])
        self.assertNotIn("--password", " ".join(command))
        self.assertIn("--log_queries=0", command[5])
        self.assertIn("user = 'candidate'", command[-1])
        self.assertNotIn("SELECT query,", command[-1])
        for raw in ("", "not JSON", '{"exception":"missing fields"}', json.dumps(dict(row, timestamp="bad"))):
            run, _, _, _ = self.source_runner("clickhouse", query=raw)
            if raw:
                with self.assertRaises((collector.Refused, ValueError)):
                    collector.query_source("own-project", run)
            else:
                self.assertEqual(collector.query_source("own-project", run), [])
        run, info, _, _ = self.source_runner("clickhouse", query=json.dumps(row))
        info["Config"]["Labels"]["com.docker.compose.project"] = "foreign"
        with self.assertRaises(collector.Refused):
            collector.query_source("own-project", run)
        manifest = self.publish({"clickhouse-query": records})
        self.assertIn("7 days", manifest["sources"]["clickhouse-query"]["retention"])

    def test_collect_task_and_query_failure_distinct_from_empty(self):
        self.binding()
        with mock.patch.object(collector, "docker_source", return_value=""), \
             mock.patch.object(collector, "task_source", return_value=[]), \
             mock.patch.object(collector, "query_source", side_effect=collector.Refused("synthetic-secret")):
            result = collector.collect(self.state, "own", "own-project")
        self.assertTrue(result["sources"]["airflow-task"]["empty"])
        self.assertEqual(result["sources"]["clickhouse-query"]["status"], "failed")
        self.assertNotIn("synthetic-secret", json.dumps(result))
        self.assertEqual(result["sources"]["bi-build"]["status"], "failed")

    def test_period_multiline_continuation_and_invalid_ranges(self):
        raw = ("2026-12-09T09:00:00Z old\ncontinuation old\n"
               "2026-12-09T10:00:00Z error\nTraceback\n" + " traceback detail\n" * 5000 +
               "2026-12-09T11:00:00Z new\n")
        self.publish({"airflow-task": collector.log_records(raw, "dag_id=own/attempt=1.log")})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            cursor, output = None, ""
            while True:
                result = client.read_page("https://example.invalid", "secret", "own", "airflow-task", cursor,
                                         "2026-12-09T10:00:00Z", "2026-12-09T10:00:00Z")
                output += result["text"]
                cursor = result["next"]
                if cursor is None:
                    break
            self.assertEqual(output, "2026-12-09T10:00:00Z error\nTraceback\n" + " traceback detail\n" * 5000)
            for since, until in (("2026-12-09T10:00:00", None), ("bad", None),
                                 ("2026-12-10T00:00:00Z", "2026-12-09T00:00:00Z")):
                with self.assertRaises((bootstrap.Refused, ValueError)):
                    client.read_page("https://example.invalid", "secret", "own", "airflow-task", since=since, until=until)

    def test_docker_period_preserves_boundary_traceback_and_warns(self):
        import contextlib
        import io
        raw = ("2026-12-09T09:59:59Z Traceback\n"
               "2026-12-09T10:00:00Z   detail\n"
               "2026-12-09T10:00:01Z RuntimeError\n")
        self.publish({"bi": raw})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            result = client.read_page("https://example.invalid", "secret", "own", "bi",
                                     since="2026-12-09T10:00:00Z", until="2026-12-09T10:00:00Z")
        self.assertEqual(result["text"], raw)
        self.assertFalse(result["period"]["applied"])
        self.assertEqual(result["period"]["requested_period"]["since"], "2026-12-09T10:00:00+00:00")
        self.assertIn("physical-line", result["period"]["reason"])
        values = {"CLICKHOUSE_URL": "https://example.invalid/clickhouse/", "PAGE_PASSWORD": "private"}
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(bootstrap, "read_env", return_value=values), \
             mock.patch.object(client, "read_page", return_value=result), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(client.main(["--assignment", "own", "--service", "bi"]), 0)
        self.assertIn("period NOT applied", errors.getvalue())
        self.assertEqual(output.getvalue(), raw)

    def test_secrets_split_between_records_and_pages_are_redacted(self):
        records = [{"timestamp": None, "file": "one", "query_id": None, "text": "prefix synthetic-"},
                   {"timestamp": None, "file": "two", "query_id": None, "text": "db suffix\n"}]
        result = self.publish({"airflow-task": records, "bi": "x" * (collector.PAGE_BYTES // 4 - 3) + "synthetic-db"})
        for service in ("airflow-task", "bi"):
            text = "".join(json.loads((self.page / "diagnostics" / name).read_text())["text"]
                           for name in result["sources"][service]["pages"])
            self.assertNotIn("synthetic-db", text)
            self.assertIn("[REDACTED]", text)
            self.assertTrue(result["sources"][service]["redacted"])

    def test_query_period_and_redaction_across_record_headers(self):
        row = {"timestamp": "2026-12-09T10:00:00.123456Z", "query_id": "synthetic-db",
               "exception_code": 62, "exception": "Syntax error\n  continuation synthetic-db"}
        run, _, _, _ = self.source_runner("clickhouse", query=json.dumps(row))
        self.publish({"clickhouse-query": collector.query_source("own-project", run)})
        with mock.patch.object(client, "fetch", side_effect=self.fetch_snapshot):
            args = ("https://example.invalid", "private", "own", "clickhouse-query")
            result = client.read_page(*args, since="2026-12-09T10:00:00Z", until="2026-12-09T10:00:01Z")
            self.assertTrue(result["period"]["applied"])
            self.assertIn("continuation", result["text"])
            self.assertNotIn("synthetic-db", json.dumps(result))
            self.assertEqual(result["records"][0]["query_id"], "[REDACTED]")
            self.assertEqual(client.read_page(*args, since="2026-12-10T00:00:00Z")["text"], "")
        import contextlib
        import io
        output, errors = io.StringIO(), io.StringIO()
        values = {"CLICKHOUSE_URL": "https://example.invalid/clickhouse/", "PAGE_PASSWORD": "private"}
        with mock.patch.object(bootstrap, "read_env", return_value=values), \
             mock.patch.object(client, "read_page", return_value=result), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(client.main(["--assignment", "own", "--service", "clickhouse-query", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["records"][0]["query_id"], "[REDACTED]")
        self.assertNotIn("synthetic-db", output.getvalue())
        records = [{"timestamp": None, "file": "one", "query_id": None, "text": "Authorization: Basic "},
                   {"timestamp": None, "file": "two", "query_id": None, "text": "private-token\nhttps://user:"},
                   {"timestamp": None, "file": "three", "query_id": None, "text": "private-password@host/path\n"}]
        manifest = self.publish({"airflow-task": records})
        serialized = "".join((self.page / "diagnostics" / name).read_text()
                             for name in manifest["sources"]["airflow-task"]["pages"])
        self.assertNotIn("private-token", serialized)
        self.assertNotIn("private-password", serialized)

    def test_clickhouse_xml_retention_logging_contract(self):
        import xml.etree.ElementTree as ET
        runtime = Path(__file__).resolve().parents[1] / "runtime/clickhouse"
        config = ET.parse(runtime / "config.xml").getroot()
        self.assertEqual(config.findtext("query_log/ttl"), "event_date + INTERVAL 7 DAY DELETE")
        self.assertEqual(config.findtext("query_log/flush_interval_milliseconds"), "7500")
        users = ET.parse(runtime / "users.xml").getroot()
        self.assertEqual(users.findtext("profiles/candidate_profile/log_queries"), "1")
        self.assertEqual(users.findtext("profiles/candidate_profile/log_queries_probability"), "1")

    def test_pagination_survives_refresh_via_immutable_generation_manifest(self):
        raw = '2026-01-01T00:00:00Z ' + 'x' * (collector.PAGE_BYTES * 2) + '\n'
        first = self.publish({'bi': raw})
        gen = first['generation']
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            page0 = client.read_page('https://example.invalid', 'secret', 'own', 'bi')
            self.assertEqual(page0['next'], gen + ':1')
            self.assertIn('x', page0['text'])
        second = self.publish({'bi': 'new snapshot'})
        self.assertNotEqual(second['generation'], gen)
        self.assertEqual(set(second['retained_generations']), {second['generation'], gen})
        # Continuation binds to the generation's own manifest, not the latest pointer,
        # so the full traversal of the superseded generation stays lossless.
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            output, cursor = page0['text'], page0['next']
            while cursor is not None:
                page = client.read_page('https://example.invalid', 'secret', 'own', 'bi', cursor)
                self.assertEqual(page['collected_at'], first['collected_at'])
                output += page['text']
                cursor = page['next']
        self.assertEqual(output, collector.redact(raw, ['synthetic-db']))

    def test_refresh_between_manifest_and_page_read_is_retained(self):
        first = self.publish({'bi': 'first snapshot'})
        gen = first['generation']
        # Client read the latest manifest, then a refresh runs before the page fetch.
        manifest = json.loads((self.page / 'diagnostics' / 'manifest.json').read_text())
        self.publish({'bi': 'second snapshot'})
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            payload = client.fetch('https://example.invalid', 'secret', gen + '-bi-0.json')
            self.assertIn('first snapshot', payload['text'])
            result = client.read_page('https://example.invalid', 'secret', 'own', 'bi', cursor=gen + ':0')
        self.assertIn('first snapshot', result['text'])
        self.assertEqual(result['collected_at'], first['collected_at'])

    def test_generation_expiry_and_unknown_generation(self):
        # A stale latest is kept for the full read window after being superseded, so an
        # in-flight pagination survives the refresh; it expires only after retain_until.
        raw = '2026-01-01T00:00:00Z ' + 'x' * (collector.PAGE_BYTES * 2) + '\n'
        first = collector.publish(self.page, 'own', {'bi': raw}, ['synthetic-db'],
                                  now='2000-01-01T00:00:00+00:00')
        gen = first['generation']
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            page0 = client.read_page('https://example.invalid', 'secret', 'own', 'bi')
            self.assertTrue(page0['stale'])
            self.assertEqual(page0['next'], gen + ':1')
        superseded_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
        second = collector.publish(self.page, 'own', {'bi': 'fresh'}, ['synthetic-db'],
                                   now=superseded_at.isoformat())
        self.assertIn(gen, set(second['retained_generations']))
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            page1 = client.read_page('https://example.invalid', 'secret', 'own', 'bi', cursor=page0['next'])
            self.assertEqual(page1['collected_at'], first['collected_at'])
            with self.assertRaises(bootstrap.Refused):
                client.read_page('https://example.invalid', 'secret', 'own', 'bi', cursor='f' * 32 + ':0')
        # After the window the superseded generation expires and its cursor refuses explicitly.
        third = collector.publish(self.page, 'own', {'bi': 'newer'}, ['synthetic-db'],
                                  now=(superseded_at + dt.timedelta(
                                      seconds=collector.READ_WINDOW_SECONDS + 1)).isoformat())
        self.assertNotIn(gen, set(third['retained_generations']))
        self.assertFalse((self.page / 'diagnostics' / (gen + '-manifest.json')).exists())
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            with self.assertRaises(bootstrap.Refused):
                client.read_page('https://example.invalid', 'secret', 'own', 'bi', cursor=gen + ':0')

    def test_refresh_postponed_when_previous_within_window(self):
        self.binding()
        first = collector.publish(self.page, 'own', {'bi': 'data'}, ['synthetic-db'])
        second = collector.publish(self.page, 'own', {'bi': 'data'}, ['synthetic-db'])
        self.assertEqual(set(second['retained_generations']), {second['generation'], first['generation']})
        with mock.patch.object(collector, 'docker_source', return_value='') as source, \
             mock.patch.object(collector, 'task_source', return_value=[]), \
             mock.patch.object(collector, 'query_source', return_value=[]), \
             mock.patch.object(collector, 'publish') as publish:
            result = collector.collect(self.state, 'own', 'own-project')
        source.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(result['refresh'], 'postponed')
        self.assertEqual(json.loads((self.page / 'diagnostics' / 'manifest.json').read_text())['generation'],
                         second['generation'])

    def test_postponed_refresh_keeps_source_failure_exit_code(self):
        import contextlib
        import io
        result = {'refresh': 'postponed', 'generation': 'a' * 32,
                  'collected_at': '2000-01-01T00:00:00+00:00',
                  'sources': {'bi': {'status': 'failed'},
                              'controller-delivery': {'status': 'unavailable'}}}
        output = io.StringIO()
        with mock.patch.object(collector, 'collect', return_value=result), \
             contextlib.redirect_stdout(output):
            code = collector.main(['--state', str(self.state), '--assignment', 'own',
                                   '--project', 'own-project'])
        self.assertEqual(code, 3)
        printed = json.loads(output.getvalue())
        self.assertEqual(printed['status'], 'refresh_postponed')
        self.assertEqual(printed['summary']['status'], 'source_failures')

    def test_cleanup_refuses_unsafe_or_foreign_artifacts(self):
        directory = self.page / 'diagnostics'
        directory.mkdir(mode=0o700)
        self.private(self.state / 'owned', 'data')
        gen = 'f' * 32
        (directory / (gen + '-bi-0.json')).symlink_to(self.state / 'owned')
        (directory / '.diagnostics-temp').symlink_to(self.state / 'owned')
        before = sorted(p.name for p in directory.iterdir())
        with self.assertRaises(collector.Refused):
            collector.recover_unpublished(directory, 'own')
        self.assertEqual(sorted(p.name for p in directory.iterdir()), before)
        with self.assertRaises(collector.Refused):
            collector._cleanup_generations(directory, set(), 'own')
        self.assertEqual(sorted(p.name for p in directory.iterdir()), before)
        # Even a valid generation marker does not authorize unlinking an unsafe page.
        manifest = {'assignment': 'own', 'generation': gen,
                    'collected_at': '2026-01-01T00:00:00+00:00',
                    'sources': {'bi': {'status': 'ok', 'pages': [gen + '-bi-0.json']}}}
        collector.write_atomic(directory, gen + '-manifest.json', json.dumps(manifest).encode())
        before = sorted(p.name for p in directory.iterdir())
        with self.assertRaises(collector.Refused):
            collector._cleanup_generations(directory, set(), 'own')
        self.assertEqual(sorted(p.name for p in directory.iterdir()), before)

    def test_commit_after_latest_replace_is_not_rolled_back(self):
        import subprocess
        directory = self.page / 'diagnostics'
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import collect_diagnostics as c\n"
            "page = Path(sys.argv[2]) / 'page'\n"
            "real = c.write_atomic\n"
            "def commit_then_die(directory, name, data):\n"
            "    if name == 'manifest.json':\n"
            "        real(directory, name, data)\n"
            "        raise SystemExit(143)\n"
            "    return real(directory, name, data)\n"
            "c.write_atomic = commit_then_die\n"
            "c.publish(page, 'own', {'bi': 'data\\n'}, [])\n"
        )
        scripts_dir = str(Path(collector.__file__).resolve().parent)
        child = subprocess.Popen([sys.executable, '-c', script, scripts_dir, str(self.state)])
        child.wait(timeout=20)
        self.assertEqual(child.returncode, 143)
        manifest = json.loads((directory / 'manifest.json').read_text())
        generation = manifest['generation']
        self.assertTrue((directory / (generation + '-manifest.json')).exists())
        self.assertTrue((directory / (generation + '-bi-0.json')).exists())
        with mock.patch.object(client, 'fetch', side_effect=self.fetch_snapshot):
            result = client.read_page('https://example.invalid', 'secret', 'own', 'bi')
        self.assertEqual(result['collected_at'], manifest['collected_at'])

    def test_sigterm_cleanup_and_hardkill_recovery_bound_disk(self):
        import subprocess
        import time
        first = self.publish({'bi': 'baseline'})
        gen1 = first['generation']
        directory = self.page / 'diagnostics'
        script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import collect_diagnostics as c\n"
            "c.install_signal_handlers()\n"
            "page = Path(sys.argv[2]) / 'page'\n"
            "marker = Path(sys.argv[3])\n"
            "real = c.write_atomic\n"
            "def blocking(directory, name, data):\n"
            "    if name == 'manifest.json':\n"
            "        marker.write_text('ready')\n"
            "        marker.chmod(0o600)\n"
            "        time.sleep(60)\n"
            "    return real(directory, name, data)\n"
            "c.write_atomic = blocking\n"
            "c.publish(page, 'own', {'bi': 'line\\n' * 200000}, [])\n"
        )
        scripts_dir = str(Path(collector.__file__).resolve().parent)
        marker = self.state / 'marker'

        def spawn():
            marker.unlink(missing_ok=True)
            child = subprocess.Popen([sys.executable, '-c', script, scripts_dir, str(self.state), str(marker)])
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), 'child did not reach publication commit')
            return child

        child = spawn()
        child.terminate()
        child.wait(timeout=20)
        self.assertEqual(child.returncode, 143)
        self.assertEqual(collector._generation_ids_on_disk(directory), {gen1})
        self.assertFalse(list(directory.glob('.diagnostics-*')))

        child = spawn()
        child.kill()
        child.wait(timeout=20)
        self.assertNotEqual(collector._generation_ids_on_disk(directory), {gen1})
        collector.recover_unpublished(directory, 'own')
        self.assertEqual(collector._generation_ids_on_disk(directory), {gen1})
        self.assertFalse(list(directory.glob('.diagnostics-*')))
        self.assertEqual(json.loads((directory / 'manifest.json').read_text())['generation'], gen1)

    def test_early_sigkill_before_generation_manifest_recovers_unpublished(self):
        import subprocess
        import sys
        first = self.publish({'bi': 'baseline\n'})
        gen1 = first['generation']
        directory = self.page / 'diagnostics'
        script = (
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import collect_diagnostics as c\n"
            "page = Path(sys.argv[2]) / 'page'\n"
            "real = c.write_atomic\n"
            "def kill_after_first_page(directory, name, data):\n"
            "    real(directory, name, data)\n"
            "    if name.endswith('-bi-0.json'):\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "c.write_atomic = kill_after_first_page\n"
            "c.publish(page, 'own', {'bi': 'line\\n' * 100000}, [])\n"
        )
        scripts_dir = str(Path(collector.__file__).resolve().parent)
        child = subprocess.Popen([sys.executable, '-c', script, scripts_dir, str(self.state)])
        child.wait(timeout=20)
        self.assertLess(child.returncode, 0)
        ids = collector._generation_ids_on_disk(directory)
        self.assertNotEqual(ids, {gen1})
        orphan = (ids - {gen1}).pop()
        self.assertTrue((directory / (orphan + '-staging.json')).exists())
        self.assertFalse((directory / (orphan + '-manifest.json')).exists())
        collector.recover_unpublished(directory, 'own')
        self.assertEqual(collector._generation_ids_on_disk(directory), {gen1})
        self.assertEqual(sorted(p.name for p in directory.glob('*-staging.json')), [])
        self.assertFalse(list(directory.glob('.diagnostics-*')))
        self.assertEqual(json.loads((directory / 'manifest.json').read_text())['generation'], gen1)

    def test_early_sigkill_next_collect_continues_and_bounds_disk(self):
        import activation_diagnostics
        import subprocess
        import sys
        self.binding()
        first = collector.publish(self.page, 'own', {'bi': 'baseline\n'}, ['synthetic-db'])
        gen1 = first['generation']
        directory = self.page / 'diagnostics'
        script = (
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import collect_diagnostics as c\n"
            "page = Path(sys.argv[2]) / 'page'\n"
            "real = c.write_atomic\n"
            "def kill_after_first_page(directory, name, data):\n"
            "    real(directory, name, data)\n"
            "    if name.endswith('-bi-0.json'):\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "c.write_atomic = kill_after_first_page\n"
            "c.publish(page, 'own', {'bi': 'line\\n' * 100000}, [])\n"
        )
        scripts_dir = str(Path(collector.__file__).resolve().parent)
        child = subprocess.Popen([sys.executable, '-c', script, scripts_dir, str(self.state)])
        child.wait(timeout=20)
        self.assertLess(child.returncode, 0)
        orphan = (collector._generation_ids_on_disk(directory) - {gen1}).pop()
        for _ in range(2):
            with mock.patch.object(collector, 'docker_source', return_value=''), \
                 mock.patch.object(collector, 'task_source', return_value=[]), \
                 mock.patch.object(collector, 'query_source', return_value=[]), \
                 mock.patch.object(activation_diagnostics, 'read_sources', return_value={}):
                result = collector.collect(self.state, 'own', 'own-project')
            self.assertEqual(result['assignment'], 'own')
            ids = collector._generation_ids_on_disk(directory)
            self.assertNotIn(orphan, ids)
            self.assertLessEqual(len(ids), collector.MAX_RETAINED_GENERATIONS)
            self.assertEqual(sorted(p.name for p in directory.glob('*-staging.json')), [])
            self.assertFalse(list(directory.glob('.diagnostics-*')))

    def test_foreign_assignment_and_unsafe_staging_markers_fail_closed(self):
        directory = self.page / 'diagnostics'
        directory.mkdir(mode=0o700)
        self.private(self.state / 'owned', 'data')
        gen = 'a' * 32
        self.private(directory / (gen + '-staging.json'),
                     json.dumps({'assignment': 'foreign', 'generation': gen,
                                 'provenance': collector.STAGING_PROVENANCE}))
        self.private(directory / (gen + '-bi-0.json'), '{"text":"x"}')
        before = sorted(p.name for p in directory.iterdir())
        with self.assertRaises(collector.Refused):
            collector.recover_unpublished(directory, 'own')
        self.assertEqual(sorted(p.name for p in directory.iterdir()), before)
        # Foreign generation manifest without a staging marker.
        (directory / (gen + '-staging.json')).unlink()
        manifest = {'assignment': 'foreign', 'generation': gen,
                    'collected_at': '2026-01-01T00:00:00+00:00',
                    'sources': {'bi': {'status': 'ok', 'pages': [gen + '-bi-0.json']}}}
        collector.write_atomic(directory, gen + '-manifest.json', json.dumps(manifest).encode())
        before = sorted(p.name for p in directory.iterdir())
        with self.assertRaises(collector.Refused):
            collector._cleanup_generations(directory, set(), 'own')
        self.assertEqual(sorted(p.name for p in directory.iterdir()), before)

    def test_symlink_and_hardlink_staging_markers_fail_closed(self):
        directory = self.page / 'diagnostics'
        directory.mkdir(mode=0o700)
        self.private(self.state / 'owned', 'data')
        gen = 'b' * 32
        link = directory / (gen + '-staging.json')
        link.symlink_to(self.state / 'owned')
        with self.assertRaises(collector.Refused):
            collector.recover_unpublished(directory, 'own')
        self.assertTrue(link.is_symlink())
        link.unlink()
        marker = directory / (gen + '-staging.json')
        self.private(marker, json.dumps({'assignment': 'own', 'generation': gen,
                                         'provenance': collector.STAGING_PROVENANCE}))
        os.link(marker, self.state / 'alias')
        with self.assertRaises(collector.Refused):
            collector.recover_unpublished(directory, 'own')
        self.assertEqual(marker.stat().st_nlink, 2)
        self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
