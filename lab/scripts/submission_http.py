#!/usr/bin/env python3
"""Controller-only submission UI. Serve behind a persistent HTTPS reverse proxy."""
import argparse
import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import os
import sys
import time
import urllib.parse
from wsgiref.simple_server import make_server, WSGIRequestHandler

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import archive_diagnostics
import deploy_assignment
import lab_lifecycle


class PrivateRequestHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        # Do not log request URLs: rejected requests can contain credentials in a query.
        pass


class Application:
    def __init__(self, config, origin, password, entry_config=None, yc_state_dir=None):
        self.config = config
        self.origin = archive_diagnostics._validate_origin(origin)
        if not isinstance(password, str) or not password:
            raise ValueError('Missing authentication credential')
        self.password = password
        self.entry_config = entry_config
        self.yc_state_dir = yc_state_dir

    def token(self, expires):
        message = 'submission:%s:%d' % (self.config.assignment_id, expires)
        return '%d.%s' % (expires, hmac.new(self.password.encode(), message.encode(),
                                          hashlib.sha256).hexdigest())

    def view(self):
        state = lab_lifecycle.status(self.config)
        # Never expose controller paths, raw errors or archived log content.
        return {key: state.get(key) for key in
                ('assignment_id', 'phase', 'submitted_sha', 'deployed_sha')} | {
                    'review': 'blocked_by_44',
                    'steps': {name: (state.get('steps') or {}).get(name, {}).get('status')
                              for name in ('snapshot', 'diagnostics', 'vm', 'revoke', 'entry')}}

    def __call__(self, env, start_response):
        def reply(code, body, kind='text/html; charset=utf-8'):
            raw = body.encode('utf-8')
            headers = [('Content-Type', kind), ('Content-Length', str(len(raw))),
                       ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                       ('Content-Security-Policy', "default-src 'none'; form-action 'self'; frame-ancestors 'none'"),
                       ('Referrer-Policy', 'no-referrer')]
            if code == '401 Unauthorized':
                headers.append(('WWW-Authenticate', 'Basic realm="Assignment submission", charset="UTF-8"'))
            start_response(code, headers)
            return [raw]

        auth = env.get('HTTP_AUTHORIZATION', '')
        expected = 'Basic ' + base64.b64encode(('candidate:' + self.password).encode()).decode()
        if len(auth) > 8192 or not hmac.compare_digest(auth.encode(), expected.encode()):
            return reply('401 Unauthorized', 'Authentication required')
        path = env.get('PATH_INFO', '')
        if path not in ('/submission', '/submission/status') or env.get('QUERY_STRING'):
            return reply('404 Not Found', 'Not found')
        method = env.get('REQUEST_METHOD', '')
        if method not in ('GET', 'POST') or (path.endswith('/status') and method != 'GET'):
            return reply('405 Method Not Allowed', 'Method not allowed')
        try:
            if method == 'POST':
                if env.get('HTTP_ORIGIN') != self.origin:
                    return reply('403 Forbidden', 'Origin refused')
                if env.get('CONTENT_TYPE', '') != 'application/x-www-form-urlencoded':
                    return reply('400 Bad Request', 'Invalid form')
                length = env.get('CONTENT_LENGTH', '')
                if not length.isascii() or not length.isdigit() or not 0 < int(length) <= 4096:
                    return reply('400 Bad Request', 'Invalid body size')
                raw = env['wsgi.input'].read(int(length))
                if len(raw) != int(length):
                    return reply('400 Bad Request', 'Incomplete form')
                try:
                    form = urllib.parse.parse_qs(raw.decode('ascii'), strict_parsing=True,
                                                max_num_fields=3)
                    token = form.get('csrf', [''])[0]
                    expires = int(token.split('.')[0])
                except (ValueError, UnicodeError):
                    return reply('403 Forbidden', 'Invalid confirmation')
                if (set(form) != {'csrf', 'confirm'} or form['confirm'] != ['yes']
                        or len(form['csrf']) != 1 or not time.time() <= expires <= time.time() + 1800
                        or not hmac.compare_digest(token, self.token(expires))):
                    return reply('403 Forbidden', 'Invalid confirmation')
                try:
                    lab_lifecycle.finish(self.config, entry_config=self.entry_config)
                except lab_lifecycle.LifecycleError:
                    return reply('503 Service Unavailable',
                                 'Submission incomplete. Retry is safe. See /submission/status.')
            state = self.view()
            if path.endswith('/status'):
                return reply('200 OK', json.dumps(state), 'application/json')
            deadline = lab_lifecycle.candidate_deadline(self.config.assignment_id, self.yc_state_dir)
            stamp = dt.datetime.fromtimestamp(deadline, dt.timezone.utc).isoformat()
            esc = html.escape
            body = ('<!doctype html><html lang="ru"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>Сдача задания</title><h1>Сдача задания %s</h1>'
                    '<p>Срок (UTC): %s</p><pre>%s</pre>'
                    '<p>Сдача фиксирует версию, сохраняет материалы, закрывает доступы и '
                    'останавливает среду. Автоматическая проверка пока недоступна (#44).</p>'
                    '<form method="post" action="/submission">'
                    '<input type="hidden" name="csrf" value="%s">'
                    '<label><input type="checkbox" name="confirm" value="yes" required>'
                    'Подтверждаю окончательную сдачу</label> '
                    '<button type="submit">Я закончил</button></form>'
                    '<p><a href="/submission/status">Статус JSON</a></p></html>') % (
                        esc(self.config.assignment_id), esc(stamp),
                        esc(json.dumps(state, ensure_ascii=False, indent=2)),
                        self.token(int(time.time()) + 900))
            return reply('200 OK', body)
        except (lab_lifecycle.LifecycleError, deploy_assignment.DeployError,
                archive_diagnostics.ArchiveError, OSError, ValueError):
            return reply('503 Service Unavailable', 'Controller state unavailable; no success confirmed.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deploy-config', required=True)
    parser.add_argument('--origin', required=True, help='Persistent public HTTPS origin')
    parser.add_argument('--entry-config', required=True)
    parser.add_argument('--yc-state-dir')
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    try:
        config = deploy_assignment.load_config(args.deploy_config)
        credentials = archive_diagnostics.load_credentials(config.diagnostics_credentials)
        app = Application(config, args.origin, credentials.password(), args.entry_config,
                          args.yc_state_dir)
        # Bind only to loopback. TLS and request timeouts belong to the persistent proxy.
        with make_server('127.0.0.1', args.port, app,
                         handler_class=PrivateRequestHandler) as server:
            server.serve_forever()
    except (archive_diagnostics.ArchiveError, deploy_assignment.DeployError, OSError, ValueError):
        parser.exit(2, 'Submission service refused configuration or startup.\n')


if __name__ == '__main__':
    main()
