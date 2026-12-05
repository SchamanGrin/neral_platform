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
  hardlink/спецфайл/посторонний верхний уровень, SQLite не по пути app.ini), много symlink/hardlink/посторонних записей
  (ранний SIGPIPE старого `tar tzvf | awk | grep -q` / `cut | sort -u | grep -qxv` под pipefail), ошибка tar;
  успешный restore без удаления архива;
- rehost.sh: меняет только DOMAIN/ROOT_URL, перевыпускает сертификат, не трогает секреты.
"""

import io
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
        self.docker_fail_ps = False          # docker compose ps возвращает ошибку
        self.docker_fail_up = False           # docker compose up возвращает ошибку
        self.compose_running = False          # compose ps сообщает gitea running
        self.stop_fails = False               # compose stop возвращает ошибку
        self.partial_stop = False             # после ошибки stop gitea всё ещё running (частичный stop)
        self.stop_no_restart = False          # compose stop «успешен», но gitea остаётся running (ps после stop)
        self.admin_stdout = None              # что печатает `docker exec gitea gitea ... admin user create`
        self.admin_rc = 0
        self.admin_list = None                # что печатает `admin user list --admin` (None -> rc 1)
        self.openssl_fail_req = False
        self.write_fakes()

    def cleanup(self):
        self.tmp.cleanup()

    def write_fakes(self):
        cfg = self.root / "fake.cfg"
        cfg.write_text(f"FAIL_PS={int(self.docker_fail_ps)}\nFAIL_UP={int(self.docker_fail_up)}\n"
                       f"RUNNING={int(self.compose_running)}\nSTOP_FAILS={int(self.stop_fails)}\n"
                       f"PARTIAL={int(self.partial_stop)}\nNO_RESTART={int(self.stop_no_restart)}\nADMIN_RC={self.admin_rc}\n"
                       f"ADMIN_LIST_FILE={self.root / 'admin.list'}\n")
        admin_file = self.root / "admin.out"
        if self.admin_stdout is not None:
            admin_file.write_text(self.admin_stdout)
        list_file = self.root / "admin.list"
        if self.admin_list is not None:
            list_file.write_text(self.admin_list)
        (self.binp / "docker").write_text(f'''#!/usr/bin/env bash
echo "docker $*" >>"{self.log}"
. "{cfg}"
# состояние gitea: RUNNING на старте; stop -> stopped (или частично/ложно)
state_file="{self.root}/gitea.state"
[[ -f "$state_file" ]] || echo "$RUNNING" >"$state_file"
is_running() {{ [[ $(cat "$state_file") == 1 ]]; }}
case "$1 $2" in
  "compose ps")
    [[ $FAIL_PS == 1 ]] && exit 1
    is_running && echo gitea
    exit 0;;
  "compose up")
    echo 1 >"$state_file"                       # up -d: контейнер поднимается (новый/создан заново)
    [[ $FAIL_UP == 1 ]] && exit 1; exit 0;;
  "compose stop")
    if [[ $STOP_FAILS == 1 ]]; then [[ $PARTIAL == 1 ]] || echo 0 >"$state_file"; exit 1; fi
    [[ $NO_RESTART == 1 ]] || echo 0 >"$state_file"; exit 0;;
  "compose restart") exit 0;;
  "compose pull") exit 0;;
esac
if [[ "$1" == "ps" ]]; then [[ $FAIL_PS == 1 ]] && exit 1; is_running && echo gitea-caddy; exit 0; fi
if [[ "$1" == "exec" ]]; then
  case "$*" in
    *"admin user create"*) [[ $ADMIN_RC == 0 ]] || exit $ADMIN_RC; [[ -f "{admin_file}" ]] && cat "{admin_file}"; exit 0;;
    *"admin user list"*) [[ -f "{list_file}" ]] && cat "{list_file}"; exit $?;;
    *"admin user create"*) [[ -f "{admin_file}" ]] && cat "{admin_file}"; exit 0;;
  esac
  exit 0
fi
exit 0
''')
        (self.binp / "openssl").write_text(
            '#!/usr/bin/env bash\nOPENSSL_FAIL=' + str(int(self.openssl_fail_req)) + '\n'
            'echo "openssl $*" >>"' + str(self.log) + '"\n'
            'for a in "$@"; do [[ $prev == "-keyout" || $prev == "-out" ]] && { echo fake >"$a"; chmod 600 "$a"; }; '
            '[[ $prev == "-addext" ]] && echo "$a" >>"' + str(self.root / "san") + '"; prev=$a; done\n'
            'case "$1 $2" in\n'
            '  "req -x509") [[ $OPENSSL_FAIL == 1 ]] && exit 1; exit 0;;\n'
            '  "x509 -in") [[ -s $3 ]] || exit 1; exit 0;;\n'
            '  "pkey -in") [[ -s $3 ]] || exit 1; exit 0;;\n'
            'esac\nexit 0\n')
        (self.binp / "curl").write_text('#!/usr/bin/env bash\necho "curl $*" >>"' + str(self.log) + '"\nexit 0\n')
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
        self.assertIn('gitea_cli() { docker exec gitea gitea --config /etc/gitea/app.ini "$@"; }', setup)
        self.assertIn("admin user list --admin", setup)
        self.assertIn("'user=%s\\n' \"$GITEA_ADMIN_USER\" >\"$DONE\"", setup)
        self.assertIn("--random-password", setup)
        self.assertIn("--must-change-password=false", setup)
        self.assertIn("--access-token", setup)
        self.assertIn("exec </dev/null", setup)
        self.assertNotIn("--raw", setup.split("admin user create")[1].split("\n")[1])   # --raw у user create нет
        # intent пишется до docker exec, снимается после успешной записи секретов
        i_intent = setup.index(': >"$INTENT"')
        i_exec = setup.index("gitea_cli admin user create")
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
        self.env.admin_list = "ID   Username    Email    IsActive    Type\n"
        self.env.write_fakes()
        setup = (HERE / "setup.sh").read_text()
        start = setup.index(self.SECTION[0])
        end = setup.index(self.SECTION[1])
        self.section = setup[start:end]
        (self.home / "bootstrap.sh").write_text(
            "set -euo pipefail\nexec </dev/null\numask 027\nsource '" + str(self.home / "lib.sh") + "'\n"
            f"SECRETS={self.secrets}\nGITEA_ADMIN_USER=${{GITEA_ADMIN_USER:?}}\nPATH={self.env.binp}:$PATH\n" + self.section)

    def admins(self, *names):
        """Что отвечает `admin user list --admin` — таблица, выровненная ПРОБЕЛАМИ (реальный формат v28.4.0,
        снят на живой ВМ, блок 9: `ID   Username   Email   IsActive   Type`), не TSV."""
        rows = "".join(f"{i + 1}    {n}    {n}@localhost    true    User\n" for i, n in enumerate(names))
        self.env.admin_list = "ID   Username    Email    IsActive    Type\n" + rows
        self.env.write_fakes()
        self.env.binp.joinpath("docker").write_text(self.env.binp.joinpath("docker").read_text())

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
        for f in ("admin-password", "admin-token", "bootstrap.done"):
            self.assertEqual(stat.S_IMODE((self.secrets / f).stat().st_mode), 0o600)
        self.assertEqual((self.secrets / "bootstrap.done").read_text(), "user=labadmin\n")
        self.assertFalse((self.secrets / ".admin-create.intent").exists())
        self.assertNotIn("S3cretPass", r.stdout + r.stderr + self.env.log.read_text())
        self.assertNotIn("T0ken", r.stdout + r.stderr + self.env.log.read_text())
        self.assertIn("--config /etc/gitea/app.ini admin user create", self.env.log.read_text())
        self.assertIn("--must-change-password=false", self.env.log.read_text())
        # повтор при секретах — пропуск, read-only list, без create
        self.admins("labadmin")
        self.env.log.write_text("")
        r2 = self.run_boot()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("admin user list --admin", self.env.log.read_text())
        self.assertNotIn("admin user create", self.env.log.read_text())

    def test_bootstrap_forget_setup_never_creates_second_admin(self):
        """Последовательность bootstrap -> forget -> setup: постоянный маркер остаётся, setup сверяет admin read-only,
        ни одного второго admin create. Неполные состояния (нет маркера) — STOP/adopt, тоже без create."""
        self.env.admin_stdout = "generated random password is 'p'\nAccess token was successfully created... t\n"
        self.env.write_fakes()
        self.assertEqual(self.run_boot().returncode, 0)
        # forget удаляет ровно временные секреты, маркер остаётся
        self.assertEqual(self.env.run(self.home / "admin-creds.sh", "forget", "--yes",
                                      env_extra={"GITEA_SECRETS_DIR": str(self.secrets)}).returncode, 0)
        self.assertFalse((self.secrets / "admin-password").exists())
        self.assertTrue((self.secrets / "bootstrap.done").exists(), "маркер forget не удаляет")
        # штатный повтор setup: admin есть в БД -> read-only подтверждение, ни одного create
        self.admins("labadmin")
        self.env.log.write_text("")
        r = self.run_boot()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text())
        self.assertIn("admin user list --admin", self.env.log.read_text())
        self.assertIn("не хранятся", r.stdout)
        # маркер есть, админа в БД нет (восстановлена чужая БД) -> STOP, без create
        self.admins()
        self.env.log.write_text("")
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("STOP", r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text())
        # маркер другого пользователя -> STOP
        (self.secrets / "bootstrap.done").write_text("user=someone\n")
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("другому администратору", r.stderr)
        # admin list не удался при маркере -> STOP, без create
        (self.secrets / "bootstrap.done").write_text("user=labadmin\n")
        self.env.binp.joinpath("docker").write_text(self.env.binp.joinpath("docker").read_text().replace(
            '*"admin user list"*)', '*"admin user list"*) exit 3;;*"never"*)'))      # сам CLI list падает
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("не удался", r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text())

    def test_incomplete_state_without_marker_is_stop_not_create(self):
        """Секреты без маркера / admin в БД без маркера (restored DB) / list failed — STOP без create."""
        (self.secrets / "admin-password").write_text("x\n")
        (self.secrets / "admin-token").write_text("y\n")
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("неполное", r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text() if self.env.log.exists() else "")
        (self.secrets / "admin-password").unlink(); (self.secrets / "admin-token").unlink()
        self.admins("labadmin")                       # восстановленная БД: admin есть, маркера нет
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("adopt", r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text())
        self.env.binp.joinpath("docker").write_text(self.env.binp.joinpath("docker").read_text().replace(
            '*"admin user list"*)', '*"admin user list"*) exit 3;;*"never"*)'))   # list не удался
        r = self.run_boot()
        self.assertEqual(r.returncode, 1)
        self.assertIn("нельзя доказать", r.stderr)
        self.assertNotIn("admin user create", self.env.log.read_text())
        self.assertFalse((self.secrets / ".admin-create.intent").exists())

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
        self.env.admin_list = "ID   Username    Email    IsActive    Type\n"
        self.env.write_fakes()
        hook = self.env.binp / "docker"
        hook.write_text(hook.read_text().replace(
            '*"admin user create"*) [[ $ADMIN_RC == 0 ]]',
            '*"admin user create"*) [[ -f "' + str(self.secrets / ".admin-create.intent") + '" ]] || { echo "NO INTENT" >&2; exit 99; }; [[ $ADMIN_RC == 0 ]]'))
        self.assertIn("NO INTENT", hook.read_text())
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

    def test_admin_creds_status_is_zero_with_and_without_intent_and_files(self):
        # регрессия: `status` — только отчёт (есть/нет файлы, есть/нет intent), любой из 4 исходов — rc 0.
        # Дефект: без intent последняя `[[ -e intent ]] && …` давала rc 1 под set -e — acceptance remote.sh
        # останавливался на creds_status1 как на «ошибке» при полностью рабочей установке.
        (self.secrets / ".admin-create.intent").unlink(missing_ok=True)
        for files in (False, True):
            if files:
                (self.secrets / "admin-password").write_text("p\n")
                (self.secrets / "admin-token").write_text("t\n")
            r = self.env.run(self.home / "admin-creds.sh", "status", env_extra={"GITEA_SECRETS_DIR": str(self.secrets)})
            self.assertEqual(r.returncode, 0, (files, r.stderr))
            self.assertNotIn("p\n", r.stdout)
            self.assertNotIn("ВНИМАНИЕ", r.stdout)
            self.assertEqual("\nна ВМ: admin-password\n" in "\n" + r.stdout, files)
        (self.secrets / ".admin-create.intent").write_text("")
        r = self.env.run(self.home / "admin-creds.sh", "status", env_extra={"GITEA_SECRETS_DIR": str(self.secrets)})
        self.assertEqual(r.returncode, 0)
        self.assertIn("ВНИМАНИЕ", r.stdout)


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


class BackupFailureModes(unittest.TestCase):
    """Круг ревью 2: ошибка ps — fail-closed до stop/tar; частичный stop — восстановление и nonzero без tar."""
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.home = self.env.install()
        self.bdir = self.env.root / "bk"
        self.env.compose_running = True
        self.env.write_fakes()

    def backup(self):
        return self.env.run(self.home / "backup.sh", env_extra={"GITEA_HOME": str(self.home), "GITEA_BACKUP_DIR": str(self.bdir)})

    def tar_count(self):
        return len(list(self.bdir.glob("*.tar.gz"))) + len(list(self.bdir.glob(".tmp.*"))) if self.bdir.exists() else 0

    def test_ps_failure_is_fail_closed_before_stop_and_tar(self):
        self.env.docker_fail_ps = True
        self.env.write_fakes()
        r = self.backup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("compose ps не удался", r.stderr)
        log = self.env.log.read_text()
        self.assertNotIn("compose stop", log, "ошибка ps — до остановки")
        self.assertEqual(self.tar_count(), 0, "архив не создаётся")
        self.assertEqual(r.stdout.strip(), "")

    def test_partial_stop_restarts_without_tar(self):
        """stop вернул ошибку, но gitea могла быть остановлена частично: tar не создаётся, up -d обязателен, rc 1."""
        self.env.stop_fails = True
        self.env.partial_stop = True          # после ошибки stop gitea всё ещё running
        self.env.write_fakes()
        r = self.backup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("stop не удался", r.stderr)
        log = self.env.log.read_text()
        self.assertIn("compose stop gitea caddy", log)
        self.assertIn("compose up -d", log, "восстановление после неуспешного stop")
        self.assertEqual(self.tar_count(), 0)
        self.assertEqual(r.stdout.strip(), "")

    def test_partial_stop_when_gitea_actually_stopped_is_restarted(self):
        """stop вернул ошибку и gitea действительно остановлена: без up -d сервис остался бы лежать."""
        self.env.stop_fails = True
        self.env.partial_stop = False         # state -> stopped, но stop ответил ошибкой
        self.env.write_fakes()
        r = self.backup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("compose up -d", self.env.log.read_text())
        self.assertEqual(self.tar_count(), 0)

    def test_stop_reports_ok_but_service_still_running_no_tar(self):
        self.env.stop_no_restart = True
        self.env.write_fakes()
        r = self.backup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("после stop работает", r.stderr)
        self.assertNotIn("tar czf", self.env.log.read_text())   # tar вызывается напрямую — проверяем по отсутствию архива
        self.assertEqual(self.tar_count(), 0)
        self.assertIn("compose up -d", self.env.log.read_text(), "восстановление после частичного stop")

    def test_retry_after_failure_is_a_fresh_backup_not_a_success_of_the_failed_one(self):
        """Неудачный backup (stop failed) не оставляет архива/теневого успеха; повтор — новый независимый архив."""
        self.env.stop_fails = True
        self.env.write_fakes()
        self.assertEqual(self.backup().returncode, 1)
        self.assertEqual(self.tar_count(), 0)
        self.env.stop_fails = False
        self.env.write_fakes()
        (self.env.root / "gitea.state").write_text("1")
        r = self.backup()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(list(self.bdir.glob("*.tar.gz"))), 1)
        self.assertEqual(r.stdout.strip(), str(next(self.bdir.glob("*.tar.gz"))))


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
        (self.env.root / "gitea.state").write_text("1")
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

    def _big_pack(self, name, tail, n=3000):
        """Настоящий tar.gz: n regular-записей (реалистичные длинные пути git-objects) + tail-записи в конце.
        Сам по себе большой вывод tar недостаточен: старый `… | grep -q` обходится, когда запрещённых/посторонних
        записей МНОГО (awk/sort пишут их порцией, grep выходит после первой, upstream получает SIGPIPE 141).
        Поэтому запрещённые записи генерируются отдельным помощником `_many_bad`."""
        p = self.bdir / name
        base = ["config/app.ini", "certs/gitea.crt", "certs/gitea.key", "data/data/gitea.db"]
        with tarfile.open(p, "w:gz") as t:
            for n_ in base:
                ti = tarfile.TarInfo(n_); ti.size = 10; t.addfile(ti, io.BytesIO(b"sqlite-3\0\0"))
            for i in range(n):
                ti = tarfile.TarInfo(f"data/data/gitea/log/x{i:06d}"); ti.size = 1; t.addfile(ti, io.BytesIO(b"x"))
            for kind, arc in tail:
                if kind == "symlink":
                    ti = tarfile.TarInfo(arc); ti.type = tarfile.SYMTYPE; ti.linkname = "/etc/passwd"; t.addfile(ti)
                elif kind == "hardlink":
                    ti = tarfile.TarInfo(arc); ti.type = tarfile.LNKTYPE; ti.linkname = "data/data/gitea.db"; t.addfile(ti)
                else:
                    ti = tarfile.TarInfo(arc); ti.size = 1; t.addfile(ti, io.BytesIO(b"x"))
        return p

    def _many_bad(self, name, kind, n=1500):
        """Архив backup-структуры с n запрещённых (symlink/hardlink) ИЛИ посторонних верхних записей: старые проверки
        `tar tzvf | awk | grep -q .` (типы) и `cut | sort -u | grep -qxv` (верхний уровень) под pipefail при этом
        получали SIGPIPE и пропускали запрет (блок 10)."""
        p = self.bdir / name
        with tarfile.open(p, "w:gz") as t:
            for n_ in ("config/app.ini", "certs/gitea.crt", "certs/gitea.key", "data/data/gitea.db"):
                ti = tarfile.TarInfo(n_); ti.size = 10; t.addfile(ti, io.BytesIO(b"sqlite-3\0\0"))
            for i in range(n):
                arc = f"data/data/gitea/repositories/assignments/case-{'x' * 40}.git/objects/{i:07d}"
                if kind == "symlink":
                    ti = tarfile.TarInfo(arc); ti.type = tarfile.SYMTYPE; ti.linkname = "/etc/passwd"; t.addfile(ti)
                elif kind == "hardlink":
                    ti = tarfile.TarInfo(arc); ti.type = tarfile.LNKTYPE; ti.linkname = "data/data/gitea.db"; t.addfile(ti)
                else:
                    ti = tarfile.TarInfo(f"evil{i:07d}/passwd"); ti.size = 1; t.addfile(ti, io.BytesIO(b"x"))
        return p

    def test_refuses_bad_type_in_large_archive_before_extract(self):
        """Регрессия блока 10: много symlink/hardlink/посторонних записей — старый `| grep -q` под pipefail получал
        SIGPIPE и пропускал запрет (архив распаковывался). Отказ ДО переноса в GITEA_HOME и до compose up;
        позитивный restore сохраняется."""
        for kind in ("symlink", "hardlink"):
            r = self.restore("--yes", archive=self._many_bad(f"many_{kind}.tar.gz", kind))
            self.assertEqual(r.returncode, 1, kind)
            self.assertIn("symlink, hardlink", r.stderr)
            self.assertFalse((self.dst / "data").exists(), kind)
        r = self.restore("--yes", archive=self._many_bad("many_top.tar.gz", "top", n=10000))   # <5000 старый код ещё ловил
        self.assertEqual(r.returncode, 1)
        self.assertIn("посторонние", r.stderr)
        self.assertFalse((self.dst / "data").exists())
        # одиночные запрещённая/посторонняя записи в большом архиве — как раньше, отказ
        r = self.restore("--yes", archive=self._big_pack("big_link.tar.gz", [("symlink", "data/data/lnk")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("symlink, hardlink", r.stderr)
        r = self.restore("--yes", archive=self._big_pack("big_top.tar.gz", [("file", "etc/passwd")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("посторонние", r.stderr)
        # архив не читается (не gzip) — отказ до распаковки
        broken = self.bdir / "broken.tar.gz"
        broken.write_bytes(b"not a gzip archive")
        r = self.restore("--yes", archive=broken)
        self.assertEqual(r.returncode, 1)
        self.assertIn("архив не читается", r.stderr)
        self.assertFalse((self.dst / "data").exists())
        self.assertNotIn("up -d", self.env.log.read_text(), "отказ до compose up")
        self.assertFalse((self.dst / "data").exists(), "отказ до переноса в GITEA_HOME")
        # позитивный backup/restore сохраняется
        r = self.restore("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.dst / "data" / "data" / "gitea.db").exists())
        self.assertTrue(self.archive.exists())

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
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.home = self.env.install()
        self.env.compose_running = True           # gitea работает (compose up не перезапускает её)
        self.env.write_fakes()
        self.before = (self.home / "config" / "app.ini").read_text()
        self.old_crt = (self.home / "certs" / "gitea.crt").read_text()
        self.old_key = (self.home / "certs" / "gitea.key").read_text()

    def rehost(self, *args, **kw):
        return self.env.run(self.home / "rehost.sh", *args, env_extra={"GITEA_HOME": str(self.home), **kw})

    def test_rehost_requires_running_gitea_and_yes(self):
        r = self.rehost("198.51.100.4")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("compose stop", self.env.log.read_text() if self.env.log.exists() else "")
        self.env.compose_running = False; self.env.write_fakes()
        (self.env.root / "gitea.state").unlink(missing_ok=True)
        r = self.rehost("198.51.100.4", "--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("не работает", r.stderr)
        self.assertEqual((self.home / "config" / "app.ini").read_text(), self.before)

    def test_rehost_restarts_gitea_and_waits_health(self):
        """compose up не перезапускает работающую gitea — нужен явный recreate/restart; проверяется по журналу fake docker
        и по тому, что gitea была остановлена перед заменой app.ini."""
        r = self.rehost("198.51.100.4", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)       # fake curl отвечает 0: TLS не моделируется, только последовательность
        self.assertIn("перенастроено", r.stdout)
        log = self.env.log.read_text()
        self.assertIn("https://198.51.100.4/api/healthz", log, "проверка HTTPS с новым CA — после readiness")
        self.assertLess(log.index("http://127.0.0.1:3000/api/healthz"), log.index("https://198.51.100.4/api/healthz"))
        self.assertLess(log.index("compose stop gitea"), log.index("up -d --force-recreate gitea"),
                        "gitea остановлена до замены app.ini и явно пересоздана после")
        self.assertIn("compose restart caddy", log)
        self.assertIn("http://127.0.0.1:3000/api/healthz", log, "ожидание health после restart")
        after = (self.home / "config" / "app.ini").read_text()
        self.assertIn("DOMAIN = 198.51.100.4\n", after)
        self.assertIn("ROOT_URL = https://198.51.100.4/\n", after)
        stripped = after.replace("DOMAIN = 198.51.100.4", f"DOMAIN = {GITEA_HOST}").replace(
            "ROOT_URL = https://198.51.100.4/", f"ROOT_URL = https://{GITEA_HOST}/")
        self.assertEqual(stripped, self.before, "остальной app.ini не меняется (секреты, пути)")
        self.assertIn("subjectAltName=IP:198.51.100.4", (self.env.root / "san").read_text())
        self.assertEqual(stat.S_IMODE((self.home / "certs" / "gitea.key").stat().st_mode), 0o600)
        self.assertEqual(list((self.home / "certs").glob(".rehost-*")), [], "временные файлы убраны")
        self.assertEqual(list((self.home / "config").glob(".app.ini.rehost-*")), [])
        self.assertNotIn("RANDb64RANDb64", r.stdout + r.stderr)

    def test_rehost_cert_failure_keeps_old_cert_key_and_ini(self):
        self.env.openssl_fail_req = True
        self.env.write_fakes()
        r = self.rehost("198.51.100.4", "--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("старые cert/key сохранены", r.stderr)
        self.assertNotIn("unbound variable", r.stderr, "trap cleanup не должен падать на ещё не присвоенном app.ini")
        self.assertEqual(list((self.home / "certs").glob(".rehost-*")), [], "временные cert/key неудачного выпуска убраны")
        self.assertEqual((self.home / "certs" / "gitea.crt").read_text(), self.old_crt)
        self.assertEqual((self.home / "certs" / "gitea.key").read_text(), self.old_key)
        self.assertEqual((self.home / "config" / "app.ini").read_text(), self.before)
        self.assertNotIn("compose stop", self.env.log.read_text(), "до успешного выпуска gitea не трогается")

    def test_rehost_failed_ini_verification_changes_nothing(self):
        """Если новый app.ini не прошёл сверку — ничего не заменяется, gitea не останавливается."""
        (self.home / "lib.sh").write_text((self.home / "lib.sh").read_text().replace(
            'gitea_ini_key() {', 'gitea_ini_key() { [[ "$3" == ROOT_URL ]] && { echo broken; return; };'))
        r = self.rehost("198.51.100.4", "--yes")
        self.assertEqual(r.returncode, 1)
        self.assertEqual((self.home / "config" / "app.ini").read_text(), self.before)
        self.assertEqual((self.home / "certs" / "gitea.key").read_text(), self.old_key)
        self.assertNotIn("compose stop", self.env.log.read_text())


if __name__ == "__main__":
    unittest.main()
