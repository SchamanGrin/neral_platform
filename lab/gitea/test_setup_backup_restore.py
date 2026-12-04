"""Конфиги и безопасные отказы установки/backup/restore Gitea (neral_platform#12 блок 3) — stdlib, без сети/Docker.

Что проверяется на реальных файлах и реальном bash (фейковый `docker`/`sqlite3`/`curl`/`openssl` в PATH):
- compose.yaml/Caddyfile: pinned образы, gitea только 127.0.0.1, публично только 443, маршрут catch-all (не привязан
  к host) — проверяется запуском Caddyfile через конфиг-парсер-фейк, а не grep наличия 443;
- lib.sh: путь SQLite на хосте выводится из РЕАЛЬНОГО app.ini (heredoc setup.sh) + mount РЕАЛЬНОГО compose.yaml
  (data/data/gitea.db), а не из фиктивного пути, созданного тестом;
- app.ini: регистрация/Actions/webhooks/SSH отключены, Basic включён, секреты случайные, файл 600;
- bootstrap (setup.sh, секция администратора): intent до вызова, `--config`, секреты не в argv/выводе, при сбое/неверном
  выводе — intent сохранён и повтор запрещён, при успехе — файлы 600, intent снят, повтор — пропуск;
  admin-creds.sh forget удаляет только два файла и только с --yes;
- backup.sh: отказы, stop→архив→start, архив 600/dir 700, при неудачном restart — rc 1 без пути в stdout, tmp удалён;
- restore.sh: отказы (без --yes, непустой/symlink home, docker ps ошибка — fail-closed, запущенные контейнеры, чужой архив,
  hardlink/спецфайл/посторонний верхний уровень, SQLite не по пути app.ini) и успешный restore без удаления архива;
- rehost.sh: меняет только DOMAIN/ROOT_URL, перевыпускает сертификат, не трогает секреты.
"""

import os
import socket
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = {n: HERE / n for n in ("setup.sh", "backup.sh", "restore.sh", "admin-creds.sh", "rehost.sh", "lib.sh")}
GITEA_HOST = "203.0.113.9"


def setUpModule():
    def guard(*a, **k):
        raise AssertionError("network is forbidden in gitea tests")
    socket.create_connection = guard
    socket.socket.connect = guard
    for s in SCRIPTS.values():
        subprocess.run(["bash", "-n", str(s)], check=True)


class Env:
    """Временное окружение: фейковый bin, установленный Gitea_HOME, помощники запуска."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "log"
        self.binp = self.root / "bin"
        self.binp.mkdir()
        self.docker_fail_ps = False          # docker ps возвращает ошибку
        self.docker_fail_up = False           # docker compose up возвращает ошибку
        self.compose_running = False          # compose ps сообщает gitea running
        self.admin_stdout = None              # что печатает `docker exec gitea gitea ... admin user create`
        self.admin_rc = 0
        self.write_fakes()

    def cleanup(self):
        self.tmp.cleanup()

    def write_fakes(self):
        cfg = self.root / "fake.cfg"
        cfg.write_text(f"FAIL_PS={int(self.docker_fail_ps)}\nFAIL_UP={int(self.docker_fail_up)}\n"
                       f"RUNNING={int(self.compose_running)}\nADMIN_RC={self.admin_rc}\n")
        admin_file = self.root / "admin.out"
        if self.admin_stdout is not None:
            admin_file.write_text(self.admin_stdout)
        (self.binp / "docker").write_text(f'''#!/usr/bin/env bash
echo "docker $*" >>"{self.log}"
. "{cfg}"
case "$1 $2" in
  "compose ps") [[ $RUNNING == 1 ]] && echo gitea; exit 0;;
  "compose up") [[ $FAIL_UP == 1 ]] && exit 1; exit 0;;
  "compose stop") exit 0;;
  "compose pull") exit 0;;
esac
if [[ "$1" == "ps" ]]; then [[ $FAIL_PS == 1 ]] && exit 1; [[ $RUNNING == 1 ]] && echo gitea-caddy; exit 0; fi
if [[ "$1" == "exec" ]]; then
  # argv целиком в лог — тест проверяет, что в нём нет --password и есть --config
  if [[ $ADMIN_RC != 0 ]]; then exit $ADMIN_RC; fi
  [[ -f "{admin_file}" ]] && cat "{admin_file}"
  exit 0
fi
exit 0
''')
        (self.binp / "curl").write_text('#!/usr/bin/env bash\necho "curl $*" >>"' + str(self.log) + '"\nexit 0\n')
        (self.binp / "openssl").write_text('#!/usr/bin/env bash\necho "openssl $*" >>"' + str(self.log) + '"\n'
                                              'for a in "$@"; do [[ $prev == "-keyout" || $prev == "-out" ]] && echo fake >"$a"; prev=$a; done\nexit 0\n')
        (self.binp / "sqlite3").write_text('#!/usr/bin/env bash\nf=${1#file:}; f=${f%%\\?*}; [ -f "$f" ] && echo ok || exit 1\n')
        for f in self.binp.iterdir():
            f.chmod(0o755)

    def run(self, script, *args, env_extra=None, stdin=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GITEA_")}
        env["PATH"] = str(self.binp) + ":" + os.environ["PATH"]
        env["LC_ALL"] = "C"
        if env_extra:
            env.update(env_extra)
        return subprocess.run(["bash", str(script), *args], env=env, input=stdin, capture_output=True,
                              text=True, timeout=60)

    def install(self, where=None) -> Path:
        """Установленная Gitea по реальной схеме: app.ini из heredoc setup.sh, SQLite по пути из него + mount."""
        home = where or self.root / "opt" / "gitea"
        home.mkdir(parents=True, exist_ok=True)
        for n in ("compose.yaml", "Caddyfile"):
            (home / n).write_text((HERE / n).read_text())
        for n in ("backup.sh", "restore.sh", "rehost.sh", "admin-creds.sh", "lib.sh"):
            (home / n).write_text((HERE / n).read_text())
        (home / "config").mkdir(exist_ok=True)
        (home / "certs").mkdir(exist_ok=True)
        (home / "certs" / "gitea.key").write_text("key")
        (home / "certs" / "gitea.crt").write_text("crt")
        ini = home / "config" / "app.ini"
        if not ini.exists():
            ini.write_text(rendered_app_ini(home / "app.ini.tmp", GITEA_HOST))
            (home / "app.ini.tmp").unlink(missing_ok=True)
        db = host_db_path(home)
        (home / db).parent.mkdir(parents=True, exist_ok=True)
        (home / db).write_bytes(b"sqlite-format-3\0" * 10)
        (home / "data" / "gitea" / "repositories" / "a" / "x.git").mkdir(parents=True, exist_ok=True)
        (home / "data" / "sessions").mkdir(exist_ok=True)
        (home / "data" / "sessions" / "s1").write_text("session")
        return home


def rendered_app_ini(out: Path, host: str) -> str:
    """Реальный heredoc app.ini из setup.sh (секреты генерирует sed-фейк вместо openssl rand — детерминированно)."""
    setup = (HERE / "setup.sh").read_text()
    start = setup.index('cat >"$APP_INI" <<INI\n') + len('cat >"$APP_INI" <<INI\n')
    end = setup.index("\nINI\n", start)
    body = setup[start:end]
    fake = out.parent / "openssl"
    fake.write_text('#!/usr/bin/env bash\nif [[ "$1 $2" == "rand -base64" ]]; then echo "RANDb64RANDb64RANDb64RANDb64RANDb64=="; '
                    'else echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"; fi\n')
    fake.chmod(0o755)
    script = "set -e\numask 077\nGITEA_HOST=" + host + "\nAPP_INI=" + str(out) + '\ncat >"$APP_INI" <<INI\n' + body + "\nINI\n"
    subprocess.run(["bash", "-c", script], check=True, env={**os.environ, "PATH": str(out.parent) + ":" + os.environ["PATH"]})
    text = out.read_text()
    out.unlink()
    return text


def host_db_path(home: Path) -> str:
    r = subprocess.run(["bash", "-c", f'source "{HERE / "lib.sh"}"; gitea_db_host_path "{home}"'],
                       check=True, capture_output=True, text=True)
    return r.stdout.strip()


class ComposeCaddyLib(unittest.TestCase):
    def test_compose_pinned_and_loopback_only(self):
        text = (HERE / "compose.yaml").read_text()
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        self.assertIn("image: gitea/gitea:28.4.0-rootless", code)
        self.assertIn("image: caddy:2.10.2-alpine", code)
        ports = [l.strip() for l in code.splitlines() if l.strip().startswith("- \"")]
        self.assertEqual(sorted(ports), ['- "127.0.0.1:3000:3000"', '- "443:443"'], ports)

    def test_caddy_route_is_catch_all_https_443(self):
        """Маршрут — site address без host (`:443`): любой Host (GITEA_HOST — IP или имя) попадает на gitea:3000.
        Проверяется парсингом site blocks Caddyfile, а не grep '443'."""
        text = "\n".join(l.split("#")[0] for l in (HERE / "Caddyfile").read_text().splitlines())
        blocks, cur = [], None
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.endswith("{") and cur is None:
                cur = [s[:-1].strip()]
            elif s == "}":
                blocks.append(cur); cur = None
            elif cur is not None:
                cur.append(s)
        sites = [b for b in blocks if b[0] not in ("",)]
        self.assertEqual(len(sites), 1, sites)
        addr, *dirs = sites[0]
        # https://<пустой host>:443 — catch-all: адрес с явной схемой и без host (addresses.go: Scheme https,
        # Port 443 -> convention ok; пустой host = catch-all в autohttps.go), поэтому любой Host/IP попадает на маршрут
        self.assertEqual(addr, "https://:443", "site address — catch-all без host, не https://<фиксированный host>")
        joined = "\n".join(dirs)
        self.assertIn("reverse_proxy gitea:3000", joined)
        self.assertIn("tls /certs/gitea.crt /certs/gitea.key", joined)
        self.assertIn("auto_https off", text)

    def test_db_host_path_from_real_ini_and_mount(self):
        env = Env()
        self.addCleanup(env.cleanup)
        home = env.install()
        self.assertEqual(host_db_path(home), "data/data/gitea.db")
        self.assertTrue((home / "data" / "data" / "gitea.db").exists())
        # mount изменился -> путь следует за compose, а не за фиксированной схемой
        (home / "compose.yaml").write_text((home / "compose.yaml").read_text().replace("./data:/var/lib/gitea", "./gitea-data:/var/lib/gitea"))
        self.assertEqual(host_db_path(home), "gitea-data/data/gitea.db")
        r = subprocess.run(["bash", "-c", f'source "{HERE / "lib.sh"}"; gitea_host_path "{home / "compose.yaml"}" /elsewhere/x'],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (1, ""))


class AppIni(unittest.TestCase):
    def test_rendered_secret_and_hardening(self):
        env = Env()
        self.addCleanup(env.cleanup)
        home = env.root / "h"
        home.mkdir()
        ini = rendered_app_ini(home / "app.ini", GITEA_HOST)
        for must in ("DISABLE_REGISTRATION = true", "ENABLE_BASIC_AUTHENTICATION = true", "DISABLE_WEBHOOKS = true",
                     "DISABLE_GIT_HOOKS = true", "DISABLE_SSH = true", "REQUIRE_SIGNIN_VIEW = true", "INSTALL_LOCK = true",
                     f"ROOT_URL = https://{GITEA_HOST}/", f"DOMAIN = {GITEA_HOST}", "DB_TYPE = sqlite3",
                     "PATH = /var/lib/gitea/data/gitea.db", "ROOT = /var/lib/gitea/data/gitea/repositories",
                     "[actions]\nENABLED = false", "[packages]\nENABLED = false", "[webhook]\nENABLED = false",
                     "SECRET_KEY = RANDb64RANDb64RANDb64RANDb64RANDb64==",
                     "INTERNAL_TOKEN = 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"):
            self.assertIn(must, ini)

    def test_setup_source_bootstrap_contract(self):
        setup = (HERE / "setup.sh").read_text()
        self.assertIn(': "${GITEA_HOST:?', setup)
        self.assertIn(': "${GITEA_ADMIN_USER:?', setup)
        self.assertNotIn("--password", setup)            # пароль не в argv gitea CLI
        self.assertIn("gitea --config /etc/gitea/app.ini admin user create", setup)
        self.assertIn("--random-password", setup)
        self.assertIn("--must-change-password=false", setup)
        self.assertIn("--access-token", setup)
        self.assertIn("exec </dev/null", setup)
        self.assertNotIn("--raw", setup.split("admin user create")[1].split("\n")[1])   # --raw у user create нет
        # intent пишется до docker exec, снимается после успешной записи секретов
        i_intent = setup.index(': >"$INTENT"')
        i_exec = setup.index("docker exec gitea gitea --config")
        i_unlink = setup.index("rm -f \"$INTENT\"")
        self.assertLess(i_intent, i_exec)
        self.assertLess(setup.index('>"$SECRETS/admin-token"'), i_unlink)


class Bootstrap(unittest.TestCase):
    """Секция администратора setup.sh, вырезанная по маркерам, на реальном bash с фейковым docker."""

    SECTION = ("# --- bootstrap администратора", 'echo "готово:')

    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.secrets = self.env.root / "secrets"
        self.secrets.mkdir()
        self.home = self.env.install()
        setup = (HERE / "setup.sh").read_text()
        start = setup.index(self.SECTION[0])
        end = setup.index(self.SECTION[1])
        self.section = setup[start:end]
        (self.home / "bootstrap.sh").write_text(
            "set -euo pipefail\nexec </dev/null\numask 027\nsource '" + str(self.home / "lib.sh") + "'\n"
            f"SECRETS={self.secrets}\nGITEA_ADMIN_USER=${{GITEA_ADMIN_USER:?}}\nPATH={self.env.binp}:$PATH\n" + self.section)

    def run_boot(self):
        return self.env.run(self.home / "bootstrap.sh", env_extra={"GITEA_ADMIN_USER": "labadmin"})

    def test_success_writes_600_removes_intent_no_secret_in_output(self):
        self.env.admin_stdout = "New user 'labadmin' has been successfully created!\n" \
                                "generated random password is 'S3cretPass'\nAccess token was successfully created... T0ken\n"
        self.env.write_fakes()
        r = self.run_boot()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.secrets / "admin-password").read_text(), "S3cretPass\n")
        self.assertEqual((self.secrets / "admin-token").read_text(), "T0ken\n")
        for f in ("admin-password", "admin-token"):
            self.assertEqual(stat.S_IMODE((self.secrets / f).stat().st_mode), 0o600)
        self.assertFalse((self.secrets / ".admin-create.intent").exists())
        self.assertNotIn("S3cretPass", r.stdout + r.stderr + self.env.log.read_text())
        self.assertNotIn("T0ken", r.stdout + r.stderr + self.env.log.read_text())
        self.assertIn("--config /etc/gitea/app.ini admin user create", self.env.log.read_text())
        self.assertIn("--must-change-password=false", self.env.log.read_text())
        # повтор — пропуск без вызова docker exec
        self.env.log.write_text("")
        r2 = self.run_boot()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertNotIn("docker exec", self.env.log.read_text())

    def test_cli_failure_keeps_intent_and_blocks_retry(self):
        self.env.admin_rc = 1
        self.env.write_fakes()
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.secrets / ".admin-create.intent").exists())
        self.assertFalse((self.secrets / "admin-token").exists())
        n = self.env.log.read_text().count("docker exec")
        r2 = self.run_boot()
        self.assertEqual(r2.returncode, 1)
        self.assertIn("STOP", r2.stderr)
        self.assertEqual(self.env.log.read_text().count("docker exec"), n, "повтор — без вызова admin create")

    def test_unexpected_stdout_keeps_intent_no_files(self):
        self.env.admin_stdout = "something unexpected\n"
        self.env.write_fakes()
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("STOP", r.stderr)
        self.assertTrue((self.secrets / ".admin-create.intent").exists())
        self.assertFalse((self.secrets / "admin-password").exists())
        self.assertFalse((self.secrets / "admin-token").exists())

    def test_intent_present_before_docker_exec(self):
        self.env.admin_stdout = "generated random password is 'p'\nAccess token was successfully created... t\n"
        self.env.write_fakes()
        hook = self.env.binp / "docker"
        hook.write_text(hook.read_text().replace('if [[ "$1" == "exec" ]]; then',
                                                 'if [[ "$1" == "exec" ]]; then [[ -f "' + str(self.secrets / ".admin-create.intent") + '" ]] || { echo "NO INTENT" >&2; exit 99; }'))
        r = self.run_boot()
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_admin_creds_forget_only_two_files_with_yes(self):
        (self.secrets / "admin-password").write_text("p\n")
        (self.secrets / "admin-token").write_text("t\n")
        (self.secrets / ".admin-create.intent").write_text("")
        r = self.env.run(self.home / "admin-creds.sh", "forget", env_extra={"GITEA_SECRETS_DIR": str(self.secrets)})
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.secrets / "admin-token").exists())
        r = self.env.run(self.home / "admin-creds.sh", "status", env_extra={"GITEA_SECRETS_DIR": str(self.secrets)})
        self.assertEqual(r.returncode, 0)
        self.assertIn("admin-token", r.stdout)
        self.assertNotIn("p\n", r.stdout)
        r = self.env.run(self.home / "admin-creds.sh", "forget", "--yes", env_extra={"GITEA_SECRETS_DIR": str(self.secrets)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.secrets / "admin-password").exists())
        self.assertFalse((self.secrets / "admin-token").exists())
        self.assertTrue((self.secrets / ".admin-create.intent").exists(), "intent снимает только оператор")


class Backup(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.home = self.env.install()
        self.bdir = self.env.root / "backup"

    def env_(self, **kw):
        e = {"GITEA_HOME": str(self.home), "GITEA_BACKUP_DIR": str(self.bdir)}
        e.update(kw)
        return e

    def test_refuses_without_install_and_wrong_db_path(self):
        r = self.env.run(self.home / "backup.sh", env_extra=self.env_(GITEA_HOME=str(self.env.root / "nope")))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.env.log.exists())
        # SQLite не там, где говорит app.ini+compose -> отказ (не создаёт фиктивный путь)
        (self.home / "data" / "data" / "gitea.db").unlink()
        r = self.env.run(self.home / "backup.sh", env_extra=self.env_())
        self.assertEqual(r.returncode, 1)
        self.assertIn("data/data/gitea.db", r.stderr)
        self.assertNotIn("docker compose stop", self.env.log.read_text() if self.env.log.exists() else "")

    def test_backup_archive_contents_permissions_and_restart(self):
        self.env.compose_running = True
        self.env.write_fakes()
        r = self.env.run(self.home / "backup.sh", "nightly", env_extra=self.env_())
        self.assertEqual(r.returncode, 0, r.stderr)
        archive = self.bdir / "nightly.tar.gz"
        self.assertEqual(r.stdout.strip(), str(archive))
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.bdir.stat().st_mode), 0o700)
        with tarfile.open(archive) as t:
            names = sorted(t.getnames())
            for must in ("data/data/gitea.db", "data/gitea/repositories/a/x.git", "data/sessions/s1",
                         "config/app.ini", "certs/gitea.key", "certs/gitea.crt"):
                self.assertIn(must, names)
        log = self.env.log.read_text()
        self.assertLess(log.index("compose ps"), log.index("compose stop gitea caddy"))
        self.assertLess(log.index("compose stop gitea caddy"), log.index("compose up -d"))
        self.assertNotIn("RANDb64RANDb64", r.stdout + r.stderr + log)
        self.assertEqual(list(self.bdir.glob(".tmp.*")), [])

    def test_backup_refuses_overwrite_and_path_in_name(self):
        self.env.run(self.home / "backup.sh", "same", env_extra=self.env_())
        r = self.env.run(self.home / "backup.sh", "same", env_extra=self.env_())
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.bdir / "same.tar.gz").exists())
        for bad in ("../x", "a/b", "/abs", ".hidden", "a..b"):
            r = self.env.run(self.home / "backup.sh", bad, env_extra=self.env_())
            self.assertEqual(r.returncode, 1, bad)

    def test_backup_missing_db_refuses_before_docker(self):
        self.env.compose_running = True
        self.env.write_fakes()
        (self.home / "data" / "data" / "gitea.db").unlink()
        r = self.env.run(self.home / "backup.sh", env_extra=self.env_())
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.env.log.exists(), "отказ до docker — контейнеры не трогаются")
        self.assertEqual(list(self.bdir.glob("*")), [])

    def test_backup_failure_after_stop_restarts_and_removes_tmp(self):
        """Ошибка ПОСЛЕ stop (quick_check не ok) -> tmp удалён, контейнеры подняты, rc 1, пути в stdout нет."""
        self.env.compose_running = True
        self.env.write_fakes()
        (self.env.binp / "sqlite3").write_text("#!/usr/bin/env bash\necho 'database disk image is malformed'\n")
        (self.env.binp / "sqlite3").chmod(0o755)
        r = self.env.run(self.home / "backup.sh", env_extra=self.env_())
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.strip(), "")
        self.assertIn("quick_check не ok", r.stderr)
        log = self.env.log.read_text()
        self.assertIn("compose stop gitea caddy", log)
        self.assertIn("compose up -d", log, "после stop — restart")
        self.assertEqual(list(self.bdir.glob("*")), [], "tmp-архив удалён")

    def test_backup_restart_failure_is_nonzero_without_path(self):
        self.env.compose_running = True
        self.env.docker_fail_up = True
        self.env.write_fakes()
        r = self.env.run(self.home / "backup.sh", env_extra=self.env_())
        self.assertEqual(r.returncode, 1, "restart failed -> rc 1")
        self.assertEqual(r.stdout.strip(), "", "путь к архиву не публикуется как успех")
        self.assertIn("не поднялись", r.stderr)
        self.assertEqual(len(list(self.bdir.glob("*.tar.gz"))), 1, "готовый архив сохранён (не удаляется)")
        self.assertEqual(list(self.bdir.glob(".tmp.*")), [])


class Restore(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.src = self.env.install()
        self.bdir = self.env.root / "bk"
        r = self.env.run(self.src / "backup.sh", "good", env_extra={"GITEA_HOME": str(self.src), "GITEA_BACKUP_DIR": str(self.bdir)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.archive = self.bdir / "good.tar.gz"
        self.dst = self.env.root / "dst" / "opt" / "gitea"
        self.dst.mkdir(parents=True)
        for n in ("compose.yaml", "Caddyfile", "restore.sh", "lib.sh"):
            (self.dst / n).write_text((HERE / n).read_text())

    def env_(self, **kw):
        e = {"GITEA_HOME": str(self.dst)}
        e.update(kw)
        return e

    def restore(self, *args, archive=None, **kw):
        return self.env.run(self.dst / "restore.sh", str(archive or self.archive), *args, env_extra=self.env_(**kw))

    def test_refuses_without_yes(self):
        before = self.env.log.read_text()
        r = self.restore()
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.dst / "data").exists())
        self.assertEqual(self.env.log.read_text(), before, "без --yes — ни docker, ни распаковка")

    def test_refuses_non_empty_home_and_symlinks(self):
        for thing in ("data", "config", "certs"):
            d = self.dst / thing
            d.mkdir()
            r = self.restore("--yes")
            self.assertEqual(r.returncode, 1, thing)
            self.assertIn("не перезаписываю", r.stderr)
            d.rmdir()
        (self.dst / "config").symlink_to(self.src / "config")
        r = self.restore("--yes")
        self.assertEqual(r.returncode, 1)
        (self.dst / "config").unlink()
        # домашний каталог — symlink: отказ
        link = self.env.root / "dst" / "link"
        link.symlink_to(self.dst)
        r = self.env.run(self.dst / "restore.sh", str(self.archive), "--yes", env_extra={"GITEA_HOME": str(link)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("symlink", r.stderr)
        self.assertNotIn("up -d", self.env.log.read_text())

    def test_refuses_running_containers(self):
        self.env.compose_running = True
        self.env.write_fakes()
        r = self.restore("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("запущены", r.stderr)
        self.assertFalse((self.dst / "data").exists())

    def test_docker_ps_error_is_fail_closed(self):
        self.env.docker_fail_ps = True
        self.env.write_fakes()
        r = self.restore("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot prove containers are stopped", r.stderr)
        self.assertFalse((self.dst / "data").exists())
        self.assertNotIn("up -d", self.env.log.read_text())

    def _pack(self, name, members):
        p = self.bdir / name
        with tarfile.open(p, "w:gz") as t:
            for kind, arc in members:
                f = self.bdir / ("f_" + name + arc.replace("/", "_"))
                f.parent.mkdir(exist_ok=True)
                if kind == "file":
                    f.write_bytes(b"sqlite-format-3\0" * 10)
                    t.add(f, arcname=arc)
                elif kind == "dir":
                    f.mkdir()
                    t.add(f, arcname=arc)
                elif kind == "symlink":
                    f.symlink_to("/etc/passwd")
                    t.add(f, arcname=arc)
                elif kind == "hardlink":
                    f.write_text("x")
                    t.add(f, arcname=arc)
                    f2 = self.bdir / ("h_" + arc.replace("/", "_"))
                    os.link(f, f2)
                    t.add(f2, arcname=arc + "_hl")
        return p

    def test_refuses_foreign_and_bad_type_archives(self):
        base = [("file", "config/app.ini"), ("file", "certs/gitea.crt"), ("file", "certs/gitea.key"),
                ("file", "data/data/gitea.db")]
        r = self.restore("--yes", archive=self._pack("foreign.tar.gz", [("file", "data/readme.txt")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("не архив backup.sh", r.stderr)
        # SQLite не по пути из app.ini
        with tarfile.open(self.bdir / "src_arch.tar.gz", "w:gz") as t:
            for n in ("data/data/gitea.db", "config/app.ini", "certs/gitea.crt", "certs/gitea.key"):
                t.add(self.src / n, arcname=n)
        r = self.restore("--yes", archive=self._pack("wrongdb.tar.gz", [m for m in base if m[1] != "data/data/gitea.db"] + [("file", "data/other.db")]))
        self.assertEqual(r.returncode, 1)
        r = self.restore("--yes", archive=self._pack("link.tar.gz", base + [("symlink", "data/lnk")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("symlink, hardlink", r.stderr)
        r = self.restore("--yes", archive=self._pack("hl.tar.gz", base + [("hardlink", "data/hl")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("symlink, hardlink", r.stderr)
        r = self.restore("--yes", archive=self._pack("top.tar.gz", base + [("file", "etc/passwd")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("посторонние", r.stderr)
        self.assertFalse((self.dst / "data").exists())
        self.assertNotIn("up -d", self.env.log.read_text())

    def test_restore_into_empty_keeps_archive(self):
        self.env.log.write_text("")
        r = self.restore("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.archive.exists())
        self.assertTrue((self.dst / "data" / "data" / "gitea.db").exists())
        self.assertTrue((self.dst / "data" / "gitea" / "repositories" / "a" / "x.git").exists())
        self.assertEqual(stat.S_IMODE((self.dst / "certs" / "gitea.key").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.dst / "data").stat().st_mode), 0o700)
        self.assertNotIn("RANDb64RANDb64", r.stdout + r.stderr + self.env.log.read_text())
        self.assertIn("compose up -d", self.env.log.read_text())
        self.assertIn("plaintext", r.stdout.lower())


class Rehost(unittest.TestCase):
    def test_rehost_changes_only_domain_root_url_and_cert(self):
        env = Env()
        self.addCleanup(env.cleanup)
        home = env.install()
        before = (home / "config" / "app.ini").read_text()
        r = env.run(home / "rehost.sh", env_extra={"GITEA_HOME": str(home)})
        self.assertEqual(r.returncode, 1, "--yes обязателен")
        r = env.run(home / "rehost.sh", "198.51.100.4", "--yes", env_extra={"GITEA_HOME": str(home)})
        self.assertEqual(r.returncode, 0, r.stderr)
        after = (home / "config" / "app.ini").read_text()
        self.assertIn("DOMAIN = 198.51.100.4\n", after)
        self.assertIn("ROOT_URL = https://198.51.100.4/\n", after)
        self.assertNotIn(GITEA_HOST, after)
        stripped = after.replace("DOMAIN = 198.51.100.4", f"DOMAIN = {GITEA_HOST}").replace("ROOT_URL = https://198.51.100.4/", f"ROOT_URL = https://{GITEA_HOST}/")
        self.assertEqual(stripped, before, "остальной app.ini не меняется (секреты, пути)")
        self.assertIn("subjectAltName=IP:198.51.100.4", env.log.read_text())
        self.assertNotIn("RANDb64RANDb64", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
