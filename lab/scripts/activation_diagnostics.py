"""Private bounded activation pipe artifacts; never served directly over HTTP."""
import contextvars
import datetime as dt
import json
from pathlib import Path
import re
import uuid

from collect_diagnostics import LIMIT, Refused, private_dir, read_private, write_atomic

ACTIVE = contextvars.ContextVar('activation_diagnostics', default=None)
KEEP = 16


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Attempt:
    def __init__(self, state, assignment, sha):
        self.directory = Path(state) / 'activation-diagnostics'
        self.directory.mkdir(mode=0o700, exist_ok=True)
        private_dir(self.directory)
        self.doc = {'assignment': assignment, 'sha': sha, 'attempt': uuid.uuid4().hex,
                    'started_at': now(), 'status': 'running', 'capture': 'ok', 'records': [],
                    'steps': [], 'provenance': 'activation platform subprocess pipes; bi_deploy includes build and rollback; Docker streams already merged by lab.sh'}
        self.used = 0
        self.save()
        # Called under the assignment activation lock. Keep a finite private history.
        files = sorted(self.directory.glob('*.json'), key=lambda p: p.name)
        valid = []
        for path in files:
            if re.fullmatch(r'[0-9a-f]{32}\.json', path.name):
                doc = json.loads(read_private(path, LIMIT * 6))
                valid.append((doc['started_at'], path))
        for _, path in sorted(valid)[:-KEEP]:
            if path.name != self.doc['attempt'] + '.json':
                path.unlink()
        self.token = ACTIVE.set(self)

    def save(self):
        write_atomic(self.directory, self.doc['attempt'] + '.json', json.dumps(self.doc).encode())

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
    files = list(directory.iterdir())
    if not files:
        raise Refused('activation history unavailable')
    if len(files) > KEEP:
        raise Refused('activation history oversized')
    records, builds, attempts = [], [], []
    total = 0
    for path in sorted(files):
        if not re.fullmatch(r'[0-9a-f]{32}\.json', path.name):
            raise Refused('unexpected activation artifact')
        doc = json.loads(read_private(path, LIMIT * 6))
        if (doc['assignment'] != assignment or doc['attempt'] + '.json' != path.name
                or not re.fullmatch(r'[0-9a-f]{40}', doc['sha'])):
            raise Refused('activation attribution mismatch')
        if doc['status'] == 'running':
            raise Refused('activation capture interrupted or still running')
        if doc['status'] not in ('completed', 'failed_or_unknown'):
            raise Refused('invalid activation status')
        if doc['capture'] != 'ok':
            raise Refused('activation capture ' + doc['capture'])
        if not isinstance(doc['records'], list) or not isinstance(doc['steps'], list):
            raise Refused('invalid activation records')
        attempts.append({k: v for k, v in doc.items() if k != 'records'})
        for record in doc['records']:
            if record['sha'] != doc['sha'] or record['attempt'] != doc['attempt']:
                raise Refused('activation record mismatch')
            total += len(record['text'].encode())
            if total > LIMIT:
                raise Refused('activation retained history oversized')
            records.append(record)
            if record['step'] == 'bi_deploy':
                builds.append(record)
    meta = {'attempts': attempts, 'retention': 'latest 16 activation attempts; bounded 8MiB each; no controller delivery/fetch',
            'provenance': 'platform pipe capture; BI build/rollback merged stdout, not original Docker stream identity'}
    return {'deploy': dict(meta, records=records), 'bi-build': dict(meta, records=builds)}
