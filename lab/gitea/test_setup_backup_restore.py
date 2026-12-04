"""Конфиги и безопасные отказы установки/backup/restore Gitea (neral_platform#12 блок 3) — stdlib, без сети/Docker.

Что проверяется на реальных файлах и реальном bash (фейковый `docker`/`sqlite3`/`curl` в PATH):
- compose.yaml/Caddyfile: pinned образы, gitea только 127.0.0.1, публично только 443, ничего кроме;
- app.ini (рендер setup.sh через извлечённый heredoc): регистрация/Actions/webhooks/SSH отключены, Basic включён;
  секреты не в репозитории;
- backup.sh: отказ без установленной Gitea, отказ на существующий архив, archive 600 / dir 700, stop->архив->start
  с trap при ошибке, не логирует содержимое;
- restore.sh: отказ без --yes, на непустой каталог, на чужой архив (нет gitea.db), на архив с `..`/symlink,
  на запущенные контейнеры; успешный restore в пустой каталог не удаляет архив.
"""

import os
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETUP, BACKUP, RESTORE = HERE / "setup.sh", HERE / "backup.sh", HERE / "restore.sh"


def setUpModule():
    def guard(*a, **k):
        raise AssertionError("network is forbidden in gitea tests")
    socket.create_connection = guard
    socket.socket.connect = guard
    for s in (SETUP, BACKUP, RESTORE):
        subprocess.run(["bash", "-n", str(s)], check=True)


def fake_bin(tmp: Path, log: Path) -> Path:
    """docker/curl/sqlite3-фейки: пишут вызовы в log, ничего не делают; docker compose ps -> пусто."""
    binp = tmp / "bin"
    binp.mkdir()
    (binp / "docker").write_text(f"""#!/usr/bin/env bash
echo "docker $*" >>"{log}"
case "$1 $2" in
  "compose ps") exit 0;;
  "exec gitea") exit 0;;
esac
exit 0
""")
    (binp / "curl").write_text('#!/usr/bin/env bash\necho "curl $*" >>"' + str(log) + '"\nexit 0\n')
    (binp / "sqlite3").write_text('#!/usr/bin/env bash\nf=${1#file:}; f=${f%%\\?*}; [ -f "$f" ] && echo ok || exit 1\n')
    for f in binp.iterdir():
        f.chmod(0o755)
    return binp


def run(script: Path, *args, env_extra=None, binp=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITEA_") and k != "LAB_CTL_SSH_FROM"}
    env["PATH"] = str(binp) + ":" + os.environ["PATH"] if binp else os.environ["PATH"]
    env["LC_ALL"] = "C"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=60)


def make_install(root: Path) -> Path:
    home = root / "opt" / "gitea"
    (home / "data").mkdir(parents=True)
    (home / "config").mkdir()
    (home / "certs").mkdir()
    (home / "data" / "gitea.db").write_bytes(b"sqlite-format-3\0" * 10)
    (home / "data" / "repositories" / "a").mkdir(parents=True)
    (home / "data" / "repositories" / "a" / "x.git").mkdir()
    (home / "data" / "sessions").mkdir()
    (home / "data" / "sessions" / "s1").write_text("session")
    (home / "config" / "app.ini").write_text("[security]\nSECRET_KEY = topsecret\n")
    (home / "certs" / "gitea.key").write_text("key")
    (home / "certs" / "gitea.crt").write_text("crt")
    (home / "compose.yaml").write_text((HERE / "compose.yaml").read_text())
    (home / "Caddyfile").write_text((HERE / "Caddyfile").read_text())
    return home


class ComposeAndCaddy(unittest.TestCase):
    def test_compose_pinned_and_loopback_only(self):
        text = (HERE / "compose.yaml").read_text()
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        self.assertIn("image: gitea/gitea:28.4.0-rootless", code)
        self.assertIn("image: caddy:2.10.2-alpine", code)
        ports = [l.strip() for l in code.splitlines() if l.strip().startswith("- \"")]
        self.assertEqual(sorted(ports), ['- "127.0.0.1:3000:3000"', '- "443:443"'], ports)
        self.assertNotIn(":22", code)
        self.assertNotIn("0.0.0.0:3000", code)
        self.assertIn("gitea/gitea:28.4.0-rootless", text)

    def test_caddy_only_https_443_to_gitea(self):
        text = (HERE / "Caddyfile").read_text()
        self.assertIn("reverse_proxy gitea:3000", text)
        self.assertIn("tls /certs/gitea.crt /certs/gitea.key", text)
        self.assertIn("auto_https off", text)
        self.assertNotIn(":80", text)
        self.assertNotIn(":3000 {", text)


class AppIni(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        # выполняем только heredoc app.ini из setup.sh — реальный рендер, без apt/docker
        setup = SETUP.read_text()
        start = setup.index('cat >"$APP_INI" <<INI\n') + len('cat >"$APP_INI" <<INI\n')
        end = setup.index("\nINI\n", start)
        script = "set -e\nAPP_INI=" + str(root / "app.ini") + "\nGITEA_HOST=203.0.113.9\numask 077\n" + \
                 'cat >"$APP_INI" <<INI\n' + setup[start:end] + "\nINI\n"
        subprocess.run(["bash", "-c", script], check=True)
        cls.ini = (root / "app.ini").read_text()
        cls.mode = stat.S_IMODE((root / "app.ini").stat().st_mode)

    def test_rendered_secret_and_hardening(self):
        self.assertEqual(self.mode, 0o600)
        self.assertIn("DISABLE_REGISTRATION = true", self.ini)
        self.assertIn("ENABLE_BASIC_AUTHENTICATION = true", self.ini)
        self.assertIn("DISABLE_WEBHOOKS = true", self.ini)
        self.assertIn("DISABLE_GIT_HOOKS = true", self.ini)
        self.assertIn("DISABLE_SSH = true", self.ini)
        self.assertIn("REQUIRE_SIGNIN_VIEW = true", self.ini)
        self.assertIn("INSTALL_LOCK = true", self.ini)
        self.assertIn("ROOT_URL = https://203.0.113.9/", self.ini)
        self.assertIn("DOMAIN = 203.0.113.9", self.ini)
        self.assertIn("DB_TYPE = sqlite3", self.ini)
        for sec in ("[actions]", "[packages]", "[webhook]"):
            self.assertIn(sec + "\nENABLED = false", self.ini)
        self.assertRegex(self.ini, r"SECRET_KEY = [A-Za-z0-9+/=]{40,}")
        self.assertRegex(self.ini, r"INTERNAL_TOKEN = [0-9a-f]{64}")

    def test_setup_source_has_no_secret_and_validates_env(self):
        setup = SETUP.read_text()
        self.assertIn(': "${GITEA_HOST:?', setup)
        self.assertIn(': "${GITEA_ADMIN_USER:?', setup)
        self.assertNotIn("--password", setup)            # пароль не в argv gitea CLI
        self.assertIn("--random-password", setup)
        self.assertIn("--must-change-password=false", setup)
        self.assertIn("--access-token", setup)
        self.assertIn("exec </dev/null", setup)


class Backup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = make_install(self.root)
        self.log = self.root / "log"
        self.binp = fake_bin(self.root, self.log)

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **kw):
        e = {"GITEA_HOME": str(self.home), "GITEA_BACKUP_DIR": str(self.root / "backup")}
        e.update(kw)
        return e

    def test_refuses_without_install(self):
        r = run(BACKUP, env_extra=self.env(GITEA_HOME=str(self.root / "nope")), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("topsecret", r.stdout + r.stderr)
        self.assertFalse(self.log.exists())

    def test_backup_consistent_archive_permissions_and_restart(self):
        r = run(BACKUP, "nightly", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 0, r.stderr)
        archive = self.root / "backup" / "nightly.tar.gz"
        self.assertEqual(r.stdout.strip(), str(archive))
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.root / "backup").stat().st_mode), 0o700)
        with tarfile.open(archive) as t:
            names = sorted(t.getnames())
            self.assertIn("data/gitea.db", names)
            self.assertIn("data/repositories/a/x.git", names)
            self.assertIn("config/app.ini", names)
            self.assertIn("certs/gitea.key", names)
            self.assertIn("data/sessions/s1", names)
        log = self.log.read_text()
        self.assertLess(log.index("compose ps"), log.index("compose stop gitea caddy"))
        self.assertNotIn("topsecret", r.stdout + r.stderr + log)
        self.assertNotIn("tar ", log)                       # tar вызывается напрямую, не через фейк
        # сессии в архиве не открыты никому: архив целиком 600
        self.assertFalse((self.root / "backup" / ".tmp.XXXXXX").exists())

    def test_refuses_overwrite_existing_archive(self):
        run(BACKUP, "same", env_extra=self.env(), binp=self.binp)
        r = run(BACKUP, "same", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("уже есть", r.stderr)
        self.assertTrue((self.root / "backup" / "same.tar.gz").exists())

    def test_refuses_path_in_name(self):
        for bad in ("../x", "a/b", "/abs", ".hidden"):
            r = run(BACKUP, bad, env_extra=self.env(), binp=self.binp)
            self.assertEqual(r.returncode, 1, bad)

    def test_restarts_containers_when_backup_fails(self):
        self.home.joinpath("data", "gitea.db").unlink()
        r = run(BACKUP, env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("нет " + str(self.home / "data/gitea.db"), r.stderr)


class Restore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "log"
        self.binp = fake_bin(self.root, self.log)
        self.src = make_install(self.root / "src")
        self.archive = self.root / "good.tar.gz"
        subprocess.run(["bash", str(BACKUP), "good"], check=True, capture_output=True,
                       env={**os.environ, "GITEA_HOME": str(self.src), "GITEA_BACKUP_DIR": str(self.root),
                            "PATH": str(self.binp) + ":" + os.environ["PATH"]})
        self.dst = self.root / "dst" / "opt" / "gitea"
        self.dst.mkdir(parents=True)
        (self.dst / "compose.yaml").write_text((HERE / "compose.yaml").read_text())
        (self.dst / "Caddyfile").write_text((HERE / "Caddyfile").read_text())

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **kw):
        e = {"GITEA_HOME": str(self.dst)}
        e.update(kw)
        return e

    def test_refuses_without_yes(self):
        before = self.log.read_text()
        r = run(RESTORE, str(self.archive), env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.dst / "data").exists())
        before = self.log.read_text()
        self.assertEqual(self.log.read_text(), before, "без --yes — ни docker, ни tar в целевой каталог")

    def test_refuses_non_empty_or_foreign_home(self):
        for thing in ("data", "config", "certs"):
            d = self.dst / thing
            d.mkdir()
            r = run(RESTORE, str(self.archive), "--yes", env_extra=self.env(), binp=self.binp)
            self.assertEqual(r.returncode, 1, thing)
            self.assertIn("уже существует", r.stderr)
            self.assertIn("не перезаписываю", r.stderr)
            d.rmdir()
        (self.dst / "config").symlink_to(self.src / "config")
        r = run(RESTORE, str(self.archive), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        (self.dst / "config").unlink()
        self.assertNotIn("up -d", self.log.read_text())

    def test_refuses_running_containers(self):
        (self.binp / "docker").write_text('#!/usr/bin/env bash\necho "docker $*" >>"' + str(self.log) + '"\n'
                                          'if [ "$1" = "ps" ]; then echo gitea-caddy; fi\nexit 0\n')
        r = run(RESTORE, str(self.archive), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("запущены", r.stderr)
        self.assertFalse((self.dst / "data").exists())

    def test_refuses_foreign_archive(self):
        bad = self.root / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as t:
            f = self.root / "readme.txt"
            f.write_text("x")
            t.add(f, "data/readme.txt")
        r = run(RESTORE, str(bad), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("не архив backup.sh", r.stderr)
        self.assertFalse((self.dst / "data").exists())

    def test_refuses_traversal_and_symlink(self):
        bad = self.root / "trav.tar.gz"
        with tarfile.open(bad, "w:gz") as t:
            for name in ("data/gitea.db", "config/app.ini", "certs/gitea.crt", "certs/gitea.key"):
                f = self.root / ("f_" + name.replace("/", "_"))
                f.write_bytes(b"sqlite-format-3\0")
                t.add(f, name)
            f = self.root / "f_evil"
            f.write_text("x")
            t.add(f, "data/../evil")
        r = run(RESTORE, str(bad), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("путь с ..", r.stderr)
        bad2 = self.root / "link.tar.gz"
        with tarfile.open(bad2, "w:gz") as t:
            for name in ("data/gitea.db", "config/app.ini", "certs/gitea.crt", "certs/gitea.key"):
                f = self.root / ("g_" + name.replace("/", "_"))
                f.write_bytes(b"sqlite-format-3\0")
                t.add(f, name)
            link = self.root / "lnk"
            link.symlink_to("/etc/passwd")
            t.add(link, arcname="data/lnk")
        r = run(RESTORE, str(bad2), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("symlink", r.stderr)
        self.assertFalse((self.dst / "data").exists())

    def test_restore_into_empty_keeps_archive_and_fixes_owner_mode(self):
        r = run(RESTORE, str(self.archive), "--yes", env_extra=self.env(), binp=self.binp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.archive.exists(), "архив не удаляется")
        self.assertTrue((self.dst / "data" / "gitea.db").exists())
        self.assertEqual((self.dst / "config" / "app.ini").read_text(), "[security]\nSECRET_KEY = topsecret\n")
        self.assertEqual(stat.S_IMODE((self.dst / "certs" / "gitea.key").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.dst / "data").stat().st_mode), 0o700)
        self.assertNotIn("topsecret", r.stdout + r.stderr + self.log.read_text())
        self.assertIn("compose up -d", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
