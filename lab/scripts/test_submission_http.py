import base64
import io
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import lab_lifecycle
import submission_http


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        self.app = submission_http.Application(SimpleNamespace(assignment_id='test-01'),
                                               'https://submit.example.test', 'synthetic-password')
        self.auth = 'Basic ' + base64.b64encode(b'candidate:synthetic-password').decode()
        guard = patch('socket.create_connection', side_effect=AssertionError('No network in tests'))
        guard.start()
        self.addCleanup(guard.stop)

    def request(self, method='GET', path='/submission', body='', **extra):
        env = {'REQUEST_METHOD': method, 'PATH_INFO': path, 'QUERY_STRING': '',
               'HTTP_AUTHORIZATION': self.auth, 'HTTP_ORIGIN': self.app.origin,
               'CONTENT_TYPE': 'application/x-www-form-urlencoded',
               'CONTENT_LENGTH': str(len(body)), 'wsgi.input': io.BytesIO(body.encode())}
        env.update(extra)
        captured = {}
        def start(status, headers):
            captured.update(status=status, headers=dict(headers))
        captured['body'] = b''.join(self.app(env, start)).decode()
        return captured

    def form(self):
        return 'confirm=yes&csrf=' + self.app.token(int(time.time()) + 600)

    @patch('submission_http.lab_lifecycle.finish')
    @patch('submission_http.lab_lifecycle.candidate_deadline', return_value=2000000000)
    @patch('submission_http.lab_lifecycle.status', return_value={
        'assignment_id': 'test-01', 'phase': 'finished', 'secret': 'DO-NOT-EXPOSE',
        'steps': {'diagnostics': {'status': 'archived', 'destination': '/private/path'}}})
    def test_get_is_inert_and_status_works_without_vm(self, status, deadline, finish):
        page = self.request()
        self.assertEqual(page['status'], '200 OK')
        self.assertIn('UTC', page['body'])
        self.assertIn('Я закончил', page['body'])
        result = self.request(path='/submission/status')
        self.assertEqual(json.loads(result['body'])['review'], 'blocked_by_44')
        self.assertNotIn('DO-NOT-EXPOSE', result['body'])
        self.assertNotIn('/private/path', result['body'])
        self.assertEqual(result['headers']['Cache-Control'], 'no-store')
        finish.assert_not_called()
        self.assertEqual(deadline.call_count, 1)

    @patch('submission_http.lab_lifecycle.finish')
    def test_rejects_bad_auth_routes_origin_and_csrf(self, finish):
        self.assertEqual(self.request(HTTP_AUTHORIZATION='')['status'], '401 Unauthorized')
        self.assertEqual(self.request(path='/submission/other')['status'], '404 Not Found')
        self.assertEqual(self.request(QUERY_STRING='password=x')['status'], '404 Not Found')
        self.assertEqual(self.request('POST', body=self.form(), HTTP_ORIGIN='https://evil.test')['status'],
                         '403 Forbidden')
        other = submission_http.Application(SimpleNamespace(assignment_id='other-01'),
                                             self.app.origin, self.app.password)
        for body in ('confirm=yes&csrf=' + other.token(int(time.time()) + 600),
                     'confirm=yes&csrf=' + self.app.token(int(time.time()) - 1),
                     'confirm=yes&csrf=0.bad', self.form() + '&confirm=yes',
                     'csrf=' + self.app.token(int(time.time()) + 600)):
            self.assertEqual(self.request('POST', body=body)['status'], '403 Forbidden')
        self.assertEqual(self.request('POST', body=self.form(), CONTENT_LENGTH='999999')['status'],
                         '400 Bad Request')
        finish.assert_not_called()

    @patch('submission_http.lab_lifecycle.status', return_value={'phase': 'finished'})
    @patch('submission_http.lab_lifecycle.candidate_deadline', return_value=2000000000)
    @patch('submission_http.lab_lifecycle.finish')
    def test_post_calls_real_entrypoint_and_reports_failure_honestly(self, finish, deadline, status):
        self.assertEqual(self.request('POST', body=self.form())['status'], '200 OK')
        finish.assert_called_once_with(self.app.config, entry_config=None)
        finish.side_effect = lab_lifecycle.LifecycleError('private detail', step='diagnostics')
        result = self.request('POST', body=self.form())
        self.assertEqual(result['status'], '503 Service Unavailable')
        self.assertNotIn('private detail', result['body'])

    def test_http_to_real_finish_with_external_effects_stubbed(self):
        from test_lab_lifecycle import LifecycleTest, FakeGitea, SHA1, SHA2
        fixture = LifecycleTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.deploy_sha(SHA1)
        self.app.config = fixture.config
        real_finish = lab_lifecycle.finish
        def finish(config, entry_config=None):
            return real_finish(config, client=FakeGitea(head_sha=SHA2), yc=fixture.yc())
        with patch('submission_http.lab_lifecycle.finish', side_effect=finish), patch(
                'submission_http.lab_lifecycle.candidate_deadline', return_value=2000000000):
            self.assertEqual(self.request('POST', body=self.form())['status'], '200 OK')
            result = json.loads(self.request(path='/submission/status')['body'])
        self.assertEqual(result['phase'], lab_lifecycle.PHASE_FINISHED)
        self.assertEqual(result['submitted_sha'], SHA2)
        self.assertEqual(result['deployed_sha'], SHA1)
        self.assertTrue(fixture.yc_calls)

    @patch('submission_http.lab_lifecycle.status', side_effect=lab_lifecycle.LifecycleError('secret'))
    def test_state_failure_is_not_success(self, status):
        self.assertEqual(self.request(path='/submission/status')['status'], '503 Service Unavailable')


if __name__ == '__main__':
    unittest.main()
