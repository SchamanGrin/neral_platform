"""Synthetic installation prefix and systemctl only; no real services or Docker."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import collect_diagnostics as collector
import setup_diagnostics as setup


class SetupDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = setup.location(self.root, setup.STATE)
        self.state.mkdir(parents=True, mode=0o700)
        current = self.state.parent
        while current != self.root:
            current.chmod(0o755)
            current = current.parent
        (self.state / 'page').mkdir(mode=0o700)
        self.units = self.root / 'etc/systemd/system'
        self.units.mkdir(parents=True)
        current = self.units
        while current != self.root:
            current.chmod(0o755)
            current = current.parent
        runtime = self.state.parent
        (runtime / 'compose.yml').write_text('name: neral-lab\nservices: {}\n')
        (runtime / 'compose.yml').chmod(0o644)
        self.write('base.env', b"CLICKHOUSE_IMAGE='synthetic'\n")

    def write(self, name, data):
        collector.write_atomic(self.state, name, data)

    def configure(self, assignment='assignment-1', project=None):
        return setup.configure(assignment, project, str(self.root))

    def test_install_idempotence_and_binding_change_refused(self):
        self.assertEqual(self.configure()['project'], 'neral-lab')
        path = self.state / 'diagnostics-binding.json'
        stamp = path.stat().st_mtime_ns
        unit = self.units / (setup.UNIT + '.service')
        unit_stamp = unit.stat().st_mtime_ns
        self.configure()
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        self.assertEqual(unit.stat().st_mtime_ns, unit_stamp)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for args in [('different', None), ('assignment-1', 'other-project')]:
            with self.assertRaises(collector.Refused):
                self.configure(*args)

    def test_explicit_project_is_not_assignment_and_not_inherited(self):
        with mock.patch.dict(os.environ, {'LAB_COMPOSE_PROJECT': 'evil'}):
            self.configure(project='actual-compose')
        self.assertEqual(setup.binding(self.state)['project'], 'actual-compose')

    def test_invalid_configuration_and_overrides(self):
        for value in ('../bad', 'x\nExecStart=bad', 'a%b', '/tmp', '', None):
            with self.subTest(value=value), self.assertRaises(collector.Refused):
                self.configure(assignment=value)
        for key in ('LAB_COMPOSE_PROJECT', 'COMPOSE_PROJECT_NAME', 'LAB_PAGE_DIR', 'LAB_STATE'):
            self.write('base.env', (key + '=other\n').encode())
            with self.assertRaises(collector.Refused):
                self.configure()
        self.write('base.env', b'')
        (self.state.parent / 'compose.yml').write_text('name: other\n')
        with self.assertRaises(collector.Refused):
            self.configure()

    def test_unsafe_binding_paths_owner_modes_and_links(self):
        self.configure()
        path = self.state / 'diagnostics-binding.json'
        original = path.read_bytes()
        path.unlink()
        path.symlink_to('base.env')
        with self.assertRaises((collector.Refused, OSError)):
            self.configure()
        path.unlink()
        path.write_bytes(original)
        path.chmod(0o600)
        os.link(path, self.state / 'alias')
        with self.assertRaises(collector.Refused):
            self.configure()
        (self.state / 'alias').unlink()
        path.chmod(0o644)
        with self.assertRaises(collector.Refused):
            self.configure()
        path.chmod(0o600)
        with mock.patch.object(collector.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaises(collector.Refused):
                self.configure()

    def test_parent_symlink_and_unit_symlink_refused(self):
        self.configure()
        unit = self.units / (setup.UNIT + '.service')
        unit.unlink()
        unit.symlink_to('elsewhere')
        with self.assertRaises(setup.installer.InstallError):
            self.configure()
        page = self.state / 'page'
        page.rmdir()
        page.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(collector.Refused):
            self.configure()

    def test_no_overlap_includes_entire_collection_and_setup(self):
        with collector.collection_lock(self.state):
            with self.assertRaises(collector.Refused):
                collector.collect(self.state, 'assignment-1', 'neral-lab')
            with self.assertRaises(collector.Refused):
                self.configure()
        self.configure()

    def test_units_fixed_timeout_and_sequential_schedule(self):
        self.configure()
        service = (self.units / (setup.UNIT + '.service')).read_text()
        timer = (self.units / (setup.UNIT + '.timer')).read_text()
        for text in ('Type=oneshot', 'TimeoutStartSec=45', 'KillMode=control-group',
                     'SendSIGKILL=yes', 'Restart=no', 'SuccessExitStatus=2'):
            self.assertIn(text, service)
        self.assertNotIn('SuccessExitStatus=3', service)
        self.assertNotIn('--assignment', service)
        self.assertIn('OnUnitInactiveSec=15s', timer)
        self.assertNotIn('OnUnitActiveSec', timer)

    def test_status_no_snapshot_stale_partial_and_service_failure(self):
        self.configure()
        control = mock.Mock(side_effect=['inactive', 'success'])
        result = setup.status(str(self.root), control)
        self.assertEqual((result['timer'], result['snapshot']), ('inactive', 'no_snapshot'))
        now = dt.datetime.now(dt.timezone.utc)
        manifest = collector.publish(self.state / 'page', 'assignment-1',
                                     {s: '' for s in (*collector.SERVICES, 'airflow-task',
                                                       'clickhouse-query', 'bi-build', 'deploy')}, [],
                                     now=now.isoformat())
        result = setup.status(str(self.root), mock.Mock(side_effect=['active', 'success']), now)
        self.assertEqual(result['summary']['status'], 'partial')
        self.assertEqual(result['snapshot'], 'fresh')
        result = setup.status(str(self.root), mock.Mock(side_effect=['active', 'timeout']),
                              now + dt.timedelta(seconds=121))
        self.assertEqual(result['snapshot'], 'stale')
        self.assertEqual(result['collection'], 'failed')
        manifest['sources']['bi']['status'] = 'failed'
        self.assertEqual(collector.summary(manifest)['status'], 'source_failures')

    def test_status_shows_postponed_and_stale_snapshot(self):
        self.configure()
        now = dt.datetime.now(dt.timezone.utc)
        manifest = collector.publish(self.state / 'page', 'assignment-1',
                                     {s: '' for s in (*collector.SERVICES, 'airflow-task',
                                                       'clickhouse-query', 'bi-build', 'deploy')}, [],
                                     now=(now - dt.timedelta(seconds=200)).isoformat())
        directory = self.state / 'page/diagnostics'
        collector._write_status(directory, {'refresh': 'postponed',
                                            'generation': manifest['generation'],
                                            'collected_at': manifest['collected_at'],
                                            'summary': collector.summary(manifest),
                                            'postponed_reason': 'previous snapshot still within its read window'})
        result = setup.status(str(self.root), mock.Mock(side_effect=['active', 'success']), now)
        self.assertEqual(result['refresh'], 'postponed')
        self.assertEqual(result['snapshot'], 'stale')
        self.assertEqual(result['postponed_reason'], 'previous snapshot still within its read window')

    def test_exit_mapping_and_fixed_systemctl_commands(self):
        for status, expected in [('ok', 2), ('failed', 3)]:
            manifest = {'sources': {'bi': {'status': status},
                                   'controller-delivery': {'status': 'unavailable'}}}
            with mock.patch.object(collector, 'collect', return_value=manifest):
                self.assertEqual(collector.main(['--state', str(self.state),
                    '--assignment', 'assignment-1', '--project', 'neral-lab']), expected)
        with mock.patch.object(setup.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'active\n'
            self.assertEqual(setup.systemctl('show', setup.UNIT + '.timer'), 'active')
            self.assertEqual(run.call_args.args[0],
                             ['/usr/bin/systemctl', 'show', setup.UNIT + '.timer'])
            self.assertNotIn('shell', run.call_args.kwargs)

    def test_explicit_controls_scope_and_failure(self):
        import contextlib
        import io
        with mock.patch.object(setup.os, 'geteuid', return_value=0), \
                mock.patch.object(setup, 'binding', return_value={}), \
                mock.patch.object(setup, 'systemctl') as control, \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(setup.main(['start']), 0)
            self.assertEqual(control.call_args_list, [mock.call('daemon-reload'),
                mock.call('enable', '--now', setup.UNIT + '.timer')])
            control.reset_mock()
            self.assertEqual(setup.main(['stop']), 0)
            self.assertEqual(control.call_args_list, [
                mock.call('disable', '--now', setup.UNIT + '.timer'),
                mock.call('stop', setup.UNIT + '.service')])
            control.reset_mock()
            control.side_effect = [collector.Refused('failure'), '']
            self.assertEqual(setup.main(['stop']), 1)
            self.assertEqual(control.call_args_list[-1],
                             mock.call('stop', setup.UNIT + '.service'))

    def test_atomic_binding_failure_and_malformed_status(self):
        with mock.patch.object(collector.os, 'replace', side_effect=OSError('synthetic')):
            with self.assertRaises(OSError):
                self.configure()
        self.assertFalse((self.state / 'diagnostics-binding.json').exists())
        self.assertEqual([p.name for p in self.state.glob('.diagnostics-*')],
                         ['.diagnostics-collection.lock'])
        self.configure()
        self.write('diagnostics-binding.json', b'{"assignment": "a", "project": []}')
        with self.assertRaises(collector.Refused):
            setup.binding(self.state)

    def test_hardlinked_units_and_compose_refused(self):
        self.configure()
        unit = self.units / (setup.UNIT + '.service')
        alias = self.units / 'alias'
        os.link(unit, alias)
        with self.assertRaises(collector.Refused):
            self.configure()
        alias.unlink()
        compose = self.state.parent / 'compose.yml'
        os.link(compose, self.state.parent / 'alias')
        with self.assertRaises(collector.Refused):
            self.configure()

    def test_collection_lock_between_processes(self):
        import subprocess
        import sys
        source = ("import sys; from pathlib import Path; "
                  "import collect_diagnostics as c; "
                  "lock=c.collection_lock(Path(sys.argv[1])); lock.__enter__(); "
                  "print('locked', flush=True); sys.stdin.readline()")
        child = subprocess.Popen([sys.executable, '-c', source, str(self.state)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            with self.assertRaises(collector.Refused):
                self.configure()
        finally:
            child.communicate(input='done\n', timeout=5)
        self.assertEqual(child.returncode, 0)
        self.configure()

    def test_invalid_project_and_base_link_refused(self):
        for value in ('../bad', 'x\nExecStart=bad', 'a%b', '/tmp', ''):
            with self.subTest(value=value), self.assertRaises(collector.Refused):
                self.configure(project=value)
        base = self.state / 'base.env'
        os.link(base, self.state / 'base-alias')
        with self.assertRaises(collector.Refused):
            self.configure()

    def test_status_unsafe_or_malformed_snapshot_is_not_empty(self):
        self.configure()
        directory = self.state / 'page/diagnostics'
        directory.mkdir(mode=0o700)
        control = lambda *args: 'success'
        collector.write_atomic(directory, 'manifest.json', b'{}')
        with self.assertRaises(collector.Refused):
            setup.status(str(self.root), control)
        path = directory / 'manifest.json'
        path.unlink()
        path.symlink_to(self.state / 'base.env')
        with self.assertRaises((collector.Refused, OSError)):
            setup.status(str(self.root), control)

    def test_successful_empty_manifest_and_collection_failure_codes(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(collector, 'collect', return_value={
                    'sources': {'bi': {'status': 'ok'}}}):
                self.assertEqual(collector.main(['--state', str(self.state),
                    '--assignment', 'assignment-1', '--project', 'neral-lab']), 0)
            with mock.patch.object(collector, 'collect', side_effect=OSError('private-value')):
                self.assertEqual(collector.main(['--state', str(self.state),
                    '--assignment', 'assignment-1', '--project', 'neral-lab']), 1)


if __name__ == '__main__':
    unittest.main()
