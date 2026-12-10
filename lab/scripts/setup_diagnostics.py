#!/usr/bin/env python3
"""Explicit operator setup/control for one assignment VM; never called by lifecycle."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import collect_diagnostics as collector
import install_runtime as installer

STATE = '/opt/neral/lab/runtime/state'
UNIT = 'neral-lab-diagnostics'
SYSTEMCTL = '/usr/bin/systemctl'
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'}
SERVICE = '''[Unit]
Description=BI Lab assignment diagnostic snapshot (partial coverage)
After=docker.service

[Service]
Type=oneshot
User=root
UMask=0077
Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin
Environment=LC_ALL=C
ExecStart=/usr/bin/python3 -I /opt/neral/lab/scripts/setup_diagnostics.py collect
SuccessExitStatus=2
TimeoutStartSec=45
TimeoutStopSec=5
KillMode=control-group
SendSIGKILL=yes
Restart=no
StandardOutput=null
StandardError=null
'''
TIMER = '''[Unit]
Description=BI Lab periodic diagnostic snapshot

[Timer]
OnBootSec=15s
OnUnitInactiveSec=15s
AccuracySec=1s
Unit=neral-lab-diagnostics.service

[Install]
WantedBy=timers.target
'''


def location(prefix, path):
    return Path(installer._dest(str(prefix), path))


def binding(state):
    collector.private_dir(state)
    value = json.loads(collector.read_private(state / 'diagnostics-binding.json', 4096))
    if (not isinstance(value, dict) or set(value) != {'assignment', 'project'}
            or not all(isinstance(v, str) and collector.IDENTIFIER.fullmatch(v)
                       for v in value.values())):
        raise collector.Refused('invalid binding')
    return value


def configure(assignment, project=None, prefix='/'):
    """Fixed installed state only; prefix is a synthetic filesystem test seam."""
    if not isinstance(assignment, str) or not collector.IDENTIFIER.fullmatch(assignment):
        raise collector.Refused('invalid assignment')
    state = location(prefix, STATE)
    collector.private_dir(state)
    collector.private_dir(state / 'page')
    uid, gid = os.geteuid(), os.getegid()
    runtime = location(prefix, installer.RUNTIME_ROOT)
    installer._require_ancestors(str(prefix), str(runtime / 'compose.yml'), uid)
    # Installed platform files, not a candidate checkout or inherited Compose environment.
    compose = runtime / 'compose.yml'
    info = compose.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1):
        raise collector.Refused('unsafe installed Compose config')
    raw = installer._read_source(str(runtime), 'compose.yml')
    names = re.findall(rb'^name: ([a-z0-9][a-z0-9_-]{0,63})\s*$', raw, re.MULTILINE)
    if len(names) != 1:
        raise collector.Refused('unknown Compose default project')
    default = names[0].decode()
    # lab.sh always passes -p LAB_COMPOSE_PROJECT (default neral-lab); base.env
    # COMPOSE_PROJECT_NAME is NOT authoritative. Refuse ambiguous old overrides.
    base = collector.read_private(state / 'base.env', 65536).decode()
    if re.search(r'^\s*(?:export\s+)?(?:COMPOSE_PROJECT_NAME|LAB_COMPOSE_PROJECT|LAB_PAGE_DIR|LAB_STATE)\s*=', base, re.MULTILINE):
        raise collector.Refused('ambiguous runtime path/project overrides in base.env')
    if default != 'neral-lab':
        raise collector.Refused('Compose default differs from lab.sh default')
    project = default if project is None else project
    if not isinstance(project, str) or not collector.IDENTIFIER.fullmatch(project):
        raise collector.Refused('invalid explicit project')
    expected = {'assignment': assignment, 'project': project}
    target = state / 'diagnostics-binding.json'
    with collector.collection_lock(state):
        try:
            target.lstat()
        except FileNotFoundError:
            present = False
        else:
            present = True
        if present:
            if binding(state) != expected:
                raise collector.Refused('binding change refused; no resource adoption')
        else:
            collector.write_atomic(state, target.name, json.dumps(expected).encode())
        changed, unchanged = [], []
        for suffix, text in (('service', SERVICE), ('timer', TIMER)):
            absolute = '/etc/systemd/system/' + UNIT + '.' + suffix
            installer._require_ancestors(str(prefix), str(location(prefix, absolute)), uid)
            target_unit = location(prefix, absolute)
            if target_unit.exists() and target_unit.lstat().st_nlink != 1:
                raise collector.Refused('hardlinked unit refused')
            installer._install_file(str(prefix), absolute, text.encode(), 0o644,
                                    uid, gid, changed, unchanged)
    return {'status': 'configured', 'project': project, 'started': False}


def systemctl(*args):
    result = subprocess.run([SYSTEMCTL, *args], env=ENV, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=15, check=False)
    if result.returncode:
        raise collector.Refused('systemctl command failed')
    return result.stdout.decode('utf-8', errors='strict').strip()


def status(prefix='/', control=systemctl, now=None):
    state = location(prefix, STATE)
    bound = binding(state)
    timer = control('show', UNIT + '.timer', '--property=ActiveState', '--value')
    result = control('show', UNIT + '.service', '--property=Result', '--value')
    output = {'timer': timer, 'service_result': result, 'snapshot': 'no_snapshot'}
    if result not in ('success', ''):
        output['collection'] = 'failed'
    else:
        output['collection'] = 'no_systemd_failure_recorded'
    directory = state / 'page' / 'diagnostics'
    try:
        collector.private_dir(state / 'page')
        collector.private_dir(directory)
        manifest = json.loads(collector.read_private(directory / 'manifest.json'))
    except FileNotFoundError:
        return output
    if (not isinstance(manifest, dict) or not isinstance(manifest.get('sources'), dict)
            or set(manifest['sources']) != set((*collector.SERVICES, 'airflow-task',
                                               'clickhouse-query', 'bi-build', 'deploy',
                                               *collector.UNAVAILABLE))):
        raise collector.Refused('invalid snapshot source metadata')
    if manifest.get('assignment') != bound['assignment']:
        raise collector.Refused('snapshot assignment mismatch')
    stamp = dt.datetime.fromisoformat(manifest['collected_at'])
    if stamp.tzinfo is None:
        raise collector.Refused('invalid snapshot time')
    age = ((now or dt.datetime.now(dt.timezone.utc)) - stamp).total_seconds()
    if age < 0:
        raise collector.Refused('snapshot from future')
    output.update(snapshot='stale' if age > 120 else 'fresh', age_seconds=int(age),
                  summary=collector.summary(manifest))
    persisted = collector._read_status(directory)
    if persisted is not None:
        output['refresh'] = persisted.get('refresh')
        if persisted.get('postponed_reason'):
            output['postponed_reason'] = persisted['postponed_reason']
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('install', 'start', 'status', 'stop', 'collect'))
    parser.add_argument('--assignment')
    parser.add_argument('--project', help='explicit actual LAB_COMPOSE_PROJECT used by operator')
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise collector.Refused('root required')
        if args.action != 'install' and (args.assignment is not None or args.project is not None):
            raise collector.Refused('binding arguments only accepted for install')
        state = Path(STATE)
        if args.action == 'install':
            output = configure(args.assignment, args.project)
        elif args.action == 'collect':
            bound = binding(state)
            return collector.main(['--state', STATE, '--assignment', bound['assignment'],
                                   '--project', bound['project']])
        elif args.action == 'status':
            output = status()
        elif args.action == 'start':
            binding(state)
            systemctl('daemon-reload')
            systemctl('enable', '--now', UNIT + '.timer')
            output = {'status': 'timer_started', 'snapshot': 'not_yet_verified'}
        else:
            try:
                systemctl('disable', '--now', UNIT + '.timer')
            finally:
                systemctl('stop', UNIT + '.service')
            output = {'status': 'stopped', 'published_snapshot': 'retained_until_stale'}
        print(json.dumps(output, sort_keys=True))
        return 0
    except (collector.Refused, installer.InstallError, OSError, ValueError, KeyError,
            TypeError, AttributeError, subprocess.SubprocessError):
        print('diagnostics operation refused; no private data printed', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
