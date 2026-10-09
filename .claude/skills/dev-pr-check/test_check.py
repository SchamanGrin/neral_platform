#!/usr/bin/env python3
"""Подставные случаи dev-pr-check (спека tasks/git-guard/spec.md, раздел 4): каждая утечка поймана, чистая правка
пропущена, значение в выводе не раскрыто. Временный рабочий каталог с репозиторием и bare-удалённым.

    python3 .claude/skills/dev-pr-check/test_check.py

Ключи собираются из частей во время прогона — в файле нет строк, на которые сработала бы сама проверка.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parent / 'check.py'
PASSWORD = 'Zq7' + 'xLm2Rt9vKp4Wn8s'          # значение из подставного .env
SHORT = 'ab' + '12'                            # короче 8 — не ищется
OPENROUTER = 'sk-or' + '-v1-' + '0123456789abcdef' * 4
PEM = '-----BEGIN ' + 'RSA PRIVATE KEY-----'
PUBLIC_IP = '8.8' + '.4.4'
BUCKET = 'demo-' + 'snapshots'


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.repo = self.ws / 'proj'
        remote = self.ws / 'remote.git'
        self.git(self.ws, 'init', '-q', '--bare', '-b', 'main', str(remote))
        self.git(self.ws, 'init', '-q', '-b', 'main', str(self.repo))
        for k, v in (('user.name', 't'), ('user.email', 't@t'), ('commit.gpgsign', 'false')):
            self.git(self.repo, 'config', k, v)
        self.git(self.repo, 'remote', 'add', 'origin', str(remote))
        (self.repo / '.gitignore').write_text('.env\n.env.*\n!.env.example\n')
        (self.repo / '.env').write_text(f'PGPASSWORD={PASSWORD}\nPGUSER=postgres_user\nAPI_TOKEN={SHORT}\n'
                                        f'S3_BUCKET={BUCKET}\n')
        (self.repo / '.env.example').write_text('PGPASSWORD=\nPGUSER=postgres_user\n')
        (self.repo / 'README.md').write_text('проект\n')
        self.git(self.repo, 'add', '-A')
        self.git(self.repo, 'commit', '-qm', 'init')
        self.git(self.repo, 'push', '-q', 'origin', 'main')
        self.allow = self.ws / 'allow.txt'
        self.allow.write_text('')
        self.git(self.repo, 'switch', '-q', '-c', 'docs/demo-task')

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, cwd, *args):
        subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True)

    def commit(self, path, content, msg='demo-task: правка', force=False):
        f = self.repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content) if isinstance(content, bytes) else f.write_text(content)
        self.git(self.repo, 'add', *(['-f'] if force else []), path)
        self.git(self.repo, 'commit', '-qm', msg)

    def run_check(self):
        r = subprocess.run([sys.executable, str(CHECK), '--repo', str(self.repo), '--workspace', str(self.ws),
                            '--allow', str(self.allow), '--no-fetch'], capture_output=True, text=True)
        for secret in (PASSWORD, OPENROUTER, PUBLIC_IP):
            self.assertNotIn(secret, r.stdout, 'значение раскрыто в выводе')
        return r.returncode, r.stdout

    def assertVerdict(self, code, rule=None):
        rc, out = self.run_check()
        self.assertEqual(rc, code, out)
        if rule:
            self.assertIn(rule, out, out)
        return out

    def test_clean(self):
        self.commit('README.md', 'проект\nновая строка\n')
        self.assertVerdict(0)

    def test_env_file_blocked_example_ok(self):
        self.commit('.env.stand', 'X=1\n', force=True)
        out = self.assertVerdict(2, 'П2')
        self.assertNotIn('.env.example', out)

    def test_large_blob_and_allow(self):
        self.commit('data/big.bin', os.urandom(2 * 1024 * 1024))
        self.assertVerdict(2, 'П3')
        self.allow.write_text('proj П3 data/*.bin # тест\n')
        self.assertVerdict(0)

    def test_env_value_and_short_value(self):
        self.commit('docs/note.md', f'пароль: {PASSWORD}\n')
        self.assertVerdict(2, 'П4')

    def test_env_data_value_confirm(self):
        self.commit('run.sh', f'BUCKET=${{S3_BUCKET:-{BUCKET}}}\n')
        self.assertVerdict(1, 'П4')

    def test_short_value_ignored(self):
        self.commit('docs/note.md', f'код {SHORT}\n')
        self.assertVerdict(0)

    def test_added_then_removed(self):
        self.commit('docs/note.md', f'{PASSWORD}\n')
        self.commit('docs/note.md', 'убрано\n')
        self.assertVerdict(2, 'П4')

    def test_key_patterns(self):
        self.commit('cfg.py', f'KEY = "{OPENROUTER}"\n')
        self.assertVerdict(2, 'П5')

    def test_pem(self):
        self.commit('k.txt', PEM + '\n')
        self.assertVerdict(2, 'П5')

    def test_entropy(self):
        self.commit('cfg.py', 'API_TOKEN = "' + 'q9Xv2LmT8rPw4Kz7Nb3H' + '"\n')
        self.assertVerdict(1, 'П6')

    def test_ip(self):
        self.commit('net.md', f'сервер {PUBLIC_IP}\n')
        self.assertVerdict(1, 'П7')

    def test_ip_allowed_by_fingerprint(self):
        import hashlib
        self.commit('net.md', f'сервер {PUBLIC_IP}\n')
        self.allow.write_text(f'proj П7 sha256:{hashlib.sha256(PUBLIC_IP.encode()).hexdigest()} # тест\n')
        self.assertVerdict(0)

    def test_safe_ips_and_versions(self):
        self.commit('net.md', 'адреса 10.0.0.1, 192.0.2.1, 127.0.0.1; версия 1.26.4\n')
        self.assertVerdict(0)

    def test_foreign_commit(self):
        self.commit('a.md', 'x\n', msg='other-task: чужое')
        self.assertVerdict(1, 'П1')

    def test_local_main_ahead(self):
        self.git(self.repo, 'switch', '-q', 'main')
        self.commit('a.md', 'x\n', msg='Влить docs/other: локальный влив')
        self.git(self.repo, 'switch', '-q', '-c', 'docs/demo-task2')
        self.commit('b.md', 'y\n', msg='demo-task2: правка')
        out = self.assertVerdict(1, 'П1')
        self.assertIn('локальный main впереди', out)

    def test_merge_of_pushed_main_not_rescanned(self):
        self.commit('a.md', 'x\n')
        self.git(self.repo, 'switch', '-q', 'main')
        self.git(self.repo, 'switch', '-q', '-c', 'tmp')
        self.commit('net.md', f'сервер {PUBLIC_IP}\n', msg='tmp: уже отправлено')
        self.git(self.repo, 'switch', '-q', 'main')
        self.git(self.repo, 'merge', '-q', '--ff-only', 'tmp')
        self.git(self.repo, 'push', '-q', 'origin', 'main')
        self.git(self.repo, 'switch', '-q', 'docs/demo-task')
        self.git(self.repo, 'merge', '-q', '--no-edit', 'main')
        self.assertVerdict(0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
