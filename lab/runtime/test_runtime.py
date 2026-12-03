"""Тесты команд платформенного runtime (без Docker, сети и скачиваний) — B2, neral_platform#9.

Проверяется конфигурация и поведение lab.sh, которые можно проверить без Docker:
изоляция контейнеров (нет privileged / docker socket / host network), закреплённые образы,
пароли только из env, отказ без state, предупреждение перед разрушением raw, отсутствие
секретов в argv процессов хоста. Docker подменяется fake-скриптом в PATH, который пишет
свои аргументы в журнал. Запуск: cd lab/runtime && python3 -m unittest -v test_runtime
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
LAB_SH = HERE / "lab.sh"
COMPOSE = yaml.safe_load((HERE / "compose.yml").read_text(encoding="utf-8"))

FAKE_DOCKER = r"""#!/usr/bin/env bash
# fake docker: пишет argv построчно (NUL-разделённые) в $FAKE_LOG, код 0
printf '%s\0' "$@" >>"$FAKE_LOG"
printf '\0\0' >>"$FAKE_LOG"
exit 0
"""


class ComposeTest(unittest.TestCase):
    def test_no_privileged_socket_hostnet(self):
        for name, svc in COMPOSE["services"].items():
            self.assertNotIn("privileged", svc, name)
            self.assertNotIn("network_mode", svc, name)
            self.assertFalse(svc.get("cap_add"), name)
            for v in svc.get("volumes", []):
                self.assertNotIn("docker.sock", str(v), name)
            self.assertEqual(svc.get("security_opt"), ["no-new-privileges:true"], name)
            self.assertIn("mem_limit", svc, f"{name}: без лимита памяти")
            self.assertIn("pids_limit", svc, f"{name}: без pids_limit")

    def test_only_caddy_publishes_ports_and_only_loopback(self):
        for name, svc in COMPOSE["services"].items():
            ports = svc.get("ports", [])
            if name == "caddy":
                for p in ports:
                    self.assertTrue(str(p).startswith("127.0.0.1:"), f"caddy публикует не на loopback: {p}")
            else:
                self.assertEqual(ports, [], f"{name} публикует порты наружу")

    def test_state_in_named_volumes_restart_policy(self):
        vols = {v for svc in COMPOSE["services"].values() for v in svc.get("volumes", [])}
        self.assertIn("ch-data:/var/lib/clickhouse", vols)
        self.assertIn("pg-data:/var/lib/postgresql/data", vols)
        for name in ("clickhouse", "postgres", "airflow-webserver", "airflow-scheduler", "caddy"):
            self.assertEqual(COMPOSE["services"][name]["restart"], "unless-stopped", name)

    def test_images_pinned_by_tag_without_latest(self):
        """`image: ${VAR:-имя:тег}`: default в compose совпадает с .env.example — версия закреплена в одном
        значении, а default нужен стенду (images.py тянет образы только с разрешённой подстановкой)."""
        env = dict(
            line.split("=", 1)
            for line in (HERE / ".env.example").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#") and "=" in line
        )
        for name, svc in COMPOSE["services"].items():
            m = re.fullmatch(r"\$\{([A-Z_]+):-([^}]+)\}", svc["image"])
            self.assertTrue(m, f"{name}: образ не вида ${{VAR:-имя:тег}}: {svc['image']}")
            var, default = m.groups()
            self.assertEqual(env.get(var), default, f"{name}: default compose и .env.example расходятся")
            tag = default.rsplit(":", 1)[-1]
            self.assertNotIn(tag, ("latest", ""), f"{name}: тег не закреплён ({default})")
        # сторонние образы находит images.py стенда (шаг pull) — иначе их скачал бы compose при старте
        images_py = HERE.parents[1] / "e2e" / "stand" / "a2" / "remote" / "images.py"
        if images_py.exists():
            scanned = subprocess.run([sys.executable, "-I", str(images_py), str(HERE)],
                                     capture_output=True, text=True, check=True).stdout.split()
            external = {env[v] for v in env if v.endswith("_IMAGE") and not env[v].startswith("neral-lab/")}
            self.assertTrue(external <= set(scanned), f"стенд не найдёт образы: {external - set(scanned)}")

    def test_secrets_only_via_env_file_never_in_compose(self):
        text = (HERE / "compose.yml").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?i)password\s*[:=]\s*['\"]?[A-Za-z0-9]{8,}")
        for svc in COMPOSE["services"].values():
            self.assertIn("env_file", svc, f"{svc.get('image')}: без env_file — секреты пойдут argv")
        # пароли в environment только подстановкой ${VAR} из .env
        for svc in COMPOSE["services"].values():
            for k, v in (svc.get("environment") or {}).items():
                if isinstance(v, str) and "PASSWORD" in k.upper():
                    self.assertTrue(v.startswith("${") and v.endswith("}"), f"{k}: значение не подстановка")

    def test_env_example_has_no_secret_values(self):
        for line in (HERE / ".env.example").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.endswith("_IMAGE"):
                    continue
                self.assertEqual(v, "", f".env.example: у {k} есть значение")


class ClickhouseUsersTest(unittest.TestCase):
    def setUp(self):
        self.users = ET.parse(HERE / "clickhouse" / "users.xml").getroot().find("users")
        self.config = ET.parse(HERE / "clickhouse" / "config.xml").getroot()

    def test_passwords_from_env_only(self):
        for u in self.users:
            if u.tag == "default":  # пустой пароль + сети нигде — проверяется отдельно
                continue
            pw = u.find("password")
            self.assertIsNotNone(pw, f"{u.tag}: нет элемента password")
            self.assertTrue(pw.get("from_env"), f"{u.tag}: пароль не из env")
            self.assertFalse((pw.text or "").strip(), f"{u.tag}: пароль в открытом виде")

    def test_candidate_cannot_manage_users(self):
        for tag in ("candidate", "lab_loader"):
            self.assertEqual(self.users.find(f"{tag}/access_management").text, "0", tag)
        self.assertIsNone(self.users.find("candidate/grants"), "grants в users.xml не существуют")

    def test_default_user_closed(self):
        nets = [n.text for n in self.users.findall("default/networks/ip")]
        self.assertEqual(nets, ["::/128"])

    def test_profiles_limit_resources(self):
        for p in ("candidate_profile", "lab_loader_profile"):
            prof = ET.parse(HERE / "clickhouse" / "users.xml").getroot().find(f"profiles/{p}")
            for k in ("max_memory_usage", "max_execution_time", "max_threads"):
                self.assertIsNotNone(prof.find(k), f"{p}: нет {k}")

    def test_clickhouse_listens_internally_only(self):
        self.assertEqual(self.config.find("listen_host").text, "0.0.0.0")
        self.assertIsNotNone(self.config.find("max_server_memory_usage_to_ram_ratio"))


class LabShTest(unittest.TestCase):
    """lab.sh с fake docker в PATH: argv процессов хоста пишутся в журнал."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-rt-"))
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir()
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        self.log = self.tmp / "argv.log"
        self.state = self.tmp / "state"
        self.env = {**os.environ, "PATH": f"{self.bindir}:{os.environ['PATH']}",
                    "FAKE_LOG": str(self.log), "LAB_STATE": str(self.state)}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_lab(self, *args, stdin=None):
        return subprocess.run(["bash", str(LAB_SH), *args], env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def argv_calls(self):
        """Список вызовов docker: каждый — список аргументов."""
        if not self.log.exists():
            return []
        items = self.log.read_text().split("\0")
        calls, cur = [], []
        for it in items:
            if it == "" and cur and cur[-1] == "":
                calls.append(cur[:-1])
                cur = []
            else:
                cur.append(it)
        return [c for c in calls if c]

    def test_refuses_without_state(self):
        for cmd in (["start"], ["health"], ["reset-raw", "--yes"], ["stop"], ["dbt", "debug"],
                    ["sql", "SELECT 1"], ["destroy"], ["status"]):
            with self.subTest(cmd=cmd):
                r = self.run_lab(*cmd)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("lab.sh init", r.stderr)
                self.assertEqual(self.argv_calls(), [], "без state docker не вызывается")

    def test_reset_raw_warns_without_yes_and_does_not_touch_docker(self):
        self._make_state()
        r = self.run_lab("reset-raw")
        self.assertEqual(r.returncode, 2)
        for t in ("raw_customer", "raw_ad_spend", "retail", "не затрагиваются", "--yes"):
            self.assertIn(t, r.stdout)
        self.assertEqual(self.argv_calls(), [])

    def test_unknown_command_and_help(self):
        self.assertEqual(self.run_lab("bogus").returncode, 1)
        self.assertEqual(self.run_lab().returncode, 1)
        r = self.run_lab("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("reset-raw --yes", r.stdout)

    def test_destroy_requires_yes(self):
        self._make_state()
        r = self.run_lab("destroy")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.argv_calls(), [])
        self.assertTrue(self.state.exists())

    def test_sql_keeps_password_out_of_host_argv(self):
        self._make_state()
        r = self.run_lab("sql", "SELECT 1")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.argv_calls()
        flat = "\0".join(a for c in calls for a in c)
        self.assertNotIn("s3cret-candidate", flat)
        self.assertIn("X-ClickHouse-Key: $CLICKHOUSE_CANDIDATE_PASSWORD", flat)
        self.assertIn("SELECT 1", flat)

    def test_reset_raw_passes_dsn_via_container_env_not_host_argv(self):
        self._make_state()
        with open(self.state / "lab.log", "a"):
            pass
        # health_of(clickhouse) читает `compose ps` — fake docker печатает 'healthy' для ps
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && printf healthy; exit 0'))
        r = self.run_lab("reset-raw", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.argv_calls()
        run = [c for c in calls if c and c[0] == "run"]
        self.assertTrue(run, "загрузчик не запускается через docker run")
        flat = "\0".join(a for c in run for a in c)
        self.assertNotIn("s3cret-loader", flat, "пароль загрузчика в argv хоста")
        # в argv хоста — имя переменной для раскрытия ВНУТРИ контейнера, не значение
        self.assertIn("DSN=clickhouse://lab_loader:${CLICKHOUSE_LOADER_PASSWORD}@clickhouse:9000/retail", flat)
        self.assertNotIn("pip install", flat, "установка пакетов в рантайме запрещена")
        self.assertIn("/dataset:ro", flat)

    def test_dbt_runs_under_compose_run(self):
        self._make_state()
        r = self.run_lab("dbt", "debug")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.argv_calls()
        self.assertTrue(any(c[0] == "compose" and "run" in c and c[-3:] == ["dbt", "dbt", "debug"] for c in calls), calls)

    def test_init_state_files_and_secrets_not_printed(self):
        # fake docker отвечает на hash-password хешем; для этого нужен stdin → читаем и печатаем фиктивный хеш
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf JDJh-fake; exit 0'))
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = (self.state / ".env").read_text()
        self.assertEqual(stat.S_IMODE((self.state / ".env").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "page-password").stat().st_mode), 0o600)
        secrets = [l.split("=", 1)[1] for l in env.splitlines()
                   if l and not l.startswith("#") and "=" in l and not l.split("=")[0].endswith(("_IMAGE", "USERNAME", "AUTH_USER"))]
        # значение secrets в сообщение не попадает — только имена переменных
        short = [l.split("=", 1)[0] for l in env.splitlines()
                 if l and not l.startswith("#") and "=" in l and not l.split("=")[0].endswith(("_IMAGE", "USERNAME", "AUTH_USER"))
                 and l.split("=", 1)[0] != "LAB_BASIC_AUTH_HASH"  # bcrypt-хеш от fake docker в тесте
                 and len(l.split("=", 1)[1]) < 16]
        self.assertEqual(short, [], "короткие секреты")
        for s in secrets:
            self.assertNotIn(s, r.stdout + r.stderr, "секрет напечатан")
            self.assertNotIn(s, self.log.read_text(), "секрет в argv docker")
        self.assertTrue((self.state / "dataset" / "manifest.json").exists())
        import json
        self.assertEqual(json.loads((self.state / "dataset" / "manifest.json").read_text())["seed"], 42)
        # повторный init не перегенерирует секреты
        before = env
        r2 = self.run_lab("init")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual((self.state / ".env").read_text(), before)

    def _make_state(self):
        self.state.mkdir()
        (self.state / ".env").write_text(
            "CLICKHOUSE_IMAGE=x:1\nPOSTGRES_PASSWORD=p\nAIRFLOW_FERNET_KEY=f\nAIRFLOW_WEBSERVER_SECRET_KEY=s\n"
            "AIRFLOW_USERNAME=u\nAIRFLOW_PASSWORD=a\nCLICKHOUSE_CANDIDATE_PASSWORD=s3cret-candidate\n"
            "CLICKHOUSE_LOADER_PASSWORD=s3cret-loader\nLAB_BASIC_AUTH_USER=candidate\nLAB_BASIC_AUTH_HASH=JDJh\n")
        (self.state / ".env").chmod(0o600)
        (self.state / "dataset").mkdir()
        (self.state / "dataset" / "manifest.json").write_text("{}")


if __name__ == "__main__":
    unittest.main()
