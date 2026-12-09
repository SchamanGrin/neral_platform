"""Private bounded activation pipe artifacts; never served directly over HTTP."""
import contextvars
import datetime as dt
import json
import os
from pathlib import Path
import re
import stat
import uuid

from collect_diagnostics import LIMIT, Refused, private_dir, read_private, write_atomic

ACTIVE = contextvars.ContextVar('activation_diagnostics', default=None)
KEEP = 16
SERIALIZED_LIMIT = LIMIT * 6 + 1024 * 1024


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def artifact(path, assignment):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise Refused('owned private regular file required')
    try:
        doc = json.loads(read_private(path, SERIALIZED_LIMIT))
    except (ValueError, UnicodeError, RecursionError, Refused):
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get('assignment') != assignment:
        raise Refused('activation attribution mismatch')
    if (doc.get('attempt') != path.stem or not isinstance(doc.get('sha'), str)
            or not re.fullmatch(r'[0-9a-f]{40}', doc['sha'])):
        raise Refused('activation attribution mismatch')
    if (doc.get('status') not in ('running', 'completed', 'failed_or_unknown')
            or doc.get('capture') not in ('ok', 'oversized', 'failed')
            or not isinstance(doc.get('records'), list) or not isinstance(doc.get('steps'), list)
            or not isinstance(doc.get('provenance'), str)):
        return None
    try:
        for item in [doc] + doc['steps']:
            if dt.datetime.fromisoformat(item['started_at'].replace('Z', '+00:00')).tzinfo is None:
                return None
            if item is not doc or doc['status'] != 'running':
                if dt.datetime.fromisoformat(item['finished_at'].replace('Z', '+00:00')).tzinfo is None:
                    return None
        for step in doc['steps']:
            if (not isinstance(step.get('step'), str) or not isinstance(step.get('outcome'), str)
                    or (step.get('exit_code') is not None and type(step['exit_code']) is not int)):
                return None
        for record in doc['records']:
            if record['sha'] != doc['sha'] or record['attempt'] != doc['attempt']:
                raise Refused('activation record mismatch')
            if not isinstance(record['text'], str) or not isinstance(record['step'], str):
                return None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return doc


def history(directory, assignment):
    for path in sorted(directory.iterdir()):
        if not re.fullmatch(r'[0-9a-f]{32}\.json', path.name):
            raise Refused('unexpected activation artifact')
        yield path, artifact(path, assignment)


class Attempt:
    def __init__(self, state, assignment, sha):
        self.directory = Path(state) / 'activation-diagnostics'
        self.directory.mkdir(mode=0o700, exist_ok=True)
        private_dir(self.directory)
        self.doc = {'assignment': assignment, 'sha': sha, 'attempt': uuid.uuid4().hex,
                    'started_at': now(), 'status': 'running', 'capture': 'ok', 'records': [],
                    'steps': [], 'provenance': 'activation platform subprocess pipes; bi_deploy includes build and rollback; Docker streams already merged by lab.sh'}
        self.used = 0
        # The caller holds the assignment lock. Ambiguous artifacts consume retention slots.
        retained = [(path, {k: doc[k] for k in ('started_at', 'status')} if doc else None)
                    for path, doc in history(self.directory, assignment)]
        removable = sorted(((doc['started_at'], path) for path, doc in retained
                            if doc is not None and doc['status'] != 'running'))
        needed = max(0, len(retained) - KEEP + 1)
        if len(removable) < needed:
            raise Refused('activation retention requires manual recovery')
        for _, path in removable[:needed]:
            path.unlink()
        self.save()
        self.token = ACTIVE.set(self)

    def save(self):
        data = json.dumps(self.doc).encode()
        if len(data) > SERIALIZED_LIMIT or self.doc['capture'] != 'ok':
            self.doc['capture'] = ('oversized' if len(data) > SERIALIZED_LIMIT
                                   else self.doc['capture'])
            self.doc['records'] = []
            self.doc['steps'] = []
            data = json.dumps(self.doc).encode()
            if len(data) > SERIALIZED_LIMIT:
                raise Refused('activation metadata oversized')
        write_atomic(self.directory, self.doc['attempt'] + '.json', data)

    def finish(self, failed, step=None):
        self.doc.update(status='failed_or_unknown' if failed else 'completed', finished_at=now(),
                        failure_step=step)
        try:
            self.save()
        finally:
            ACTIVE.reset(self.token)

    def step(self, step):
        return PipeCapture(self, step)


class PipeCapture:
    def __init__(self, attempt, step):
        self.attempt, self.name = attempt, step
        self.started = now()
        self.buffers = {'stdout': bytearray(), 'stderr': bytearray()}

    def feed(self, stream, chunk):
        if self.attempt.doc['capture'] != 'ok':
            return
        if self.attempt.used + len(chunk) > LIMIT:
            self.attempt.doc['capture'] = 'oversized'
            return
        self.attempt.used += len(chunk)
        self.buffers[stream].extend(chunk)

    def finish(self, outcome, code=None):
        doc = self.attempt.doc
        doc['steps'].append({'step': self.name, 'started_at': self.started,
                             'finished_at': now(), 'outcome': outcome, 'exit_code': code})
        for stream, data in self.buffers.items():
            if data:
                doc['records'].append({'timestamp': self.started, 'file': None, 'query_id': None,
                    'sha': doc['sha'], 'attempt': doc['attempt'], 'step': self.name, 'stream': stream,
                    'text': data.decode('utf-8', errors='replace')})
        try:
            self.attempt.save()
        except (OSError, ValueError, Refused):
            doc['capture'] = 'failed'


def read_sources(state, assignment):
    directory = Path(state) / 'activation-diagnostics'
    private_dir(directory)
    count = len(list(directory.iterdir()))
    if not count:
        raise Refused('activation history unavailable')
    if count > KEEP:
        raise Refused('activation history oversized')
    records, builds, attempts, issues = [], [], [], []
    total = 0
    for path, doc in history(directory, assignment):
        if doc is None:
            issues.append({'reason': 'unreadable retained activation artifact; SHA attribution unavailable'})
            continue
        attempts.append({k: v for k, v in doc.items() if k != 'records'})
        if doc['status'] == 'running' or doc['capture'] != 'ok':
            continue
        for record in doc['records']:
            if record['sha'] != doc['sha'] or record['attempt'] != doc['attempt']:
                raise Refused('activation record mismatch')
            total += len(record['text'].encode())
            if total > LIMIT:
                raise Refused('activation retained history oversized')
            records.append(record)
            if record['step'] == 'bi_deploy':
                builds.append(record)
    meta = {'attempts': attempts, 'history_issues': issues,
            'partial': bool(issues) or any(a['status'] == 'running' or a['capture'] != 'ok'
                or any(step['outcome'] != 'exited' for step in a['steps']) for a in attempts),
            'retention': 'latest 16 activation attempts; bounded 8MiB each; no controller delivery/fetch',
            'provenance': 'platform pipe capture; BI build/rollback merged stdout, not original Docker stream identity'}
    return {'deploy': dict(meta, records=records), 'bi-build': dict(meta, records=builds)}
