"""Тесты команд платформенного runtime (без Docker, сети и скачиваний) — B2, neral_platform#9.

Проверяется конфигурация и поведение lab.sh, которые можно проверить без Docker:
изоляция контейнеров (нет privileged / docker socket / host network), закреплённые образы,
РАЗДЕЛЕНИЕ секретов по сервисам (код решения не получает платформенных реквизитов), пароли
только из env, отказ без state, предупреждение перед разрушением raw, отсутствие секретов
в argv процессов хоста, реальное маскирование значений в выводе (отрицательные проверки на
выводе/ошибках, а не по именам переменных). Docker подменяется fake-скриптом в PATH, который
пишет свои аргументы в журнал. Запуск: cd lab/runtime && python3 -m unittest -v test_runtime
"""

import os
import json
import base64
import contextlib
import importlib.util
import re
import shutil
import stat
import subprocess
import sys
import io
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
LAB_SH = HERE / "lab.sh"
RUNTIME = HERE
BI = HERE / "bi"
COMPOSE = yaml.safe_load((HERE / "compose.yml").read_text(encoding="utf-8"))

# Структура: общая часть (журнал) → # FAKE-TAIL (сюда _mode_docker вставляет свои правила) → config-ветка.
# ВАЖНО: внутри общей части и config-ветки ровно ОДИН `exit 0` — в самом конце: _mode_docker отрезает fake по
# последнему `\nexit 0`, и лишний exit в config-ветке (круг 3) выключал ps/up/build.sh правила, а без `ps bi`
# health_of пуст → lab.sh честно ждёт 2 мин → зависание всего прогона.
FAKE_DOCKER = r"""#!/usr/bin/env bash
# fake docker: пишет argv построчно (NUL-разделённые) в $FAKE_LOG, код 0. `compose config --format json` для
# bi-deploy отдаёт тома bi В СХЕМЕ compose (long syntax): named volume → services.bi.volumes[].type=volume,
# source=ЛОГИЧЕСКОЕ имя (bi-solution), фактическое имя (<project>_<name>) — в top-level volumes[<source>].name
# (дефект круга 3: lab.sh монтировал логическое имя → другой том, runtime видел пустоту). FAKE_BI_VOL_SOLUTION/
# FAKE_BI_VOL_OUTPUTS — путь хоста → bind (type=bind, source=путь, без записи в top-level volumes).
printf '%s\0' "$@" >>"$FAKE_LOG"
printf '\0\0' >>"$FAKE_LOG"
# FAKE-TAIL
if [[ "$1" == compose && " $* " == *" config --format json "* ]]; then
  if [[ -z "${FAKE_LOG:-}" ]]; then exit 0; fi
  # FAKE_COMPOSE_CONFIG (файл с готовым ответом в схеме compose) приоритетнее встроенных шаблонов
  if [[ -n "${FAKE_COMPOSE_CONFIG:-}" ]]; then cat "$FAKE_COMPOSE_CONFIG"
  elif [[ -n "${FAKE_BI_VOL_SOLUTION:-}${FAKE_BI_VOL_OUTPUTS:-}" ]]; then
    printf '{"name":"neral-lab","services":{"bi":{"volumes":[{"type":"bind","source":"%s","target":"/solution"},{"type":"bind","source":"%s","target":"/outputs"}]}},"volumes":{"clickhouse-data":{},"airflow-logs":{}}}\n' \
      "${FAKE_BI_VOL_SOLUTION:-/srv/bi/solution}" "${FAKE_BI_VOL_OUTPUTS:-/srv/bi/outputs}"
  else
    printf '{"name":"neral-lab","services":{"bi":{"volumes":[{"type":"volume","source":"bi-solution","target":"/solution","read_only":true},{"type":"volume","source":"bi-outputs","target":"/outputs","read_only":true}]}},"volumes":{"bi-solution":{"name":"neral-lab_bi-solution"},"bi-outputs":{"name":"neral-lab_bi-outputs"},"clickhouse-data":{"name":"neral-lab_clickhouse-data"}}}\n'
  fi
fi
exit 0
"""
FAKE_TAIL_MARK = "# FAKE-TAIL"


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
        for name in ("clickhouse", "postgres", "airflow-webserver", "airflow-scheduler", "bi", "caddy"):
            self.assertEqual(COMPOSE["services"][name]["restart"], "unless-stopped", name)
        # BI: writable outputs — отдельный том, исходники образа не монтируются (read-only в образе)
        self.assertIn("bi-outputs", COMPOSE["volumes"])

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

    PLATFORM_SECRETS = {"CLICKHOUSE_LOADER_PASSWORD", "POSTGRES_PASSWORD", "AIRFLOW_FERNET_KEY",
                       "AIRFLOW_WEBSERVER_SECRET_KEY", "AIRFLOW_PASSWORD", "LAB_BASIC_AUTH_HASH"}
    # Airflow — единый процесс со своими DB credentials (Postgres) и ключами шифрования: это его
    # собственные реквизиты, а не платформенные; код решения (DAG в scheduler) их видит — названное
    # ограничение. Но Airflow НЕ должен видеть пароль загрузчика, basic-auth Caddy и пароль ui-пользователя.
    AIRFLOW_OWN = {"POSTGRES_PASSWORD", "AIRFLOW_FERNET_KEY", "AIRFLOW_WEBSERVER_SECRET_KEY"}
    SOLUTION_SERVICES = {"airflow-scheduler", "airflow-webserver", "dbt"}
    # BI — платформенный сервис визуализации (не код решения): получает ту же границу, что dbt — ТОЛЬКО
    # пароль candidate; никаких loader/admin/Airflow/basic-auth секретов
    BI_SERVICE = "bi"

    def _env_vars(self, svc):
        """Имена переменных окружения, которые сервис получает подстановкой ${VAR}."""
        out = set()
        for v in (svc.get("environment") or {}).values():
            out |= set(re.findall(r"\$\{([A-Z_]+)", str(v)))
        return out

    def test_no_service_env_file_and_no_secret_literal_in_compose(self):
        text = (HERE / "compose.yml").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?i)password\s*[:=]\s*['\"]?[A-Za-z0-9]{8,}")
        for name, svc in COMPOSE["services"].items():
            # общий env_file отдаёт ВСЕ секреты всем контейнерам — запрещено; только environment с ${VAR}
            self.assertNotIn("env_file", svc, f"{name}: env_file отдаёт все секреты контейнеру")

    def test_solution_code_gets_no_platform_credentials(self):
        for name in self.SOLUTION_SERVICES:
            vars_ = self._env_vars(COMPOSE["services"][name])
            leaked = vars_ & (self.PLATFORM_SECRETS - self.AIRFLOW_OWN)
            self.assertEqual(leaked, set(), f"{name}: код решения получает платформенные секреты {leaked}")
            self.assertIn("CLICKHOUSE_CANDIDATE_PASSWORD", vars_, f"{name}: нет пароля candidate")
        # dbt — не Airflow: никаких реквизитов Airflow
        self.assertEqual(self._env_vars(COMPOSE["services"]["dbt"]), {"CLICKHOUSE_CANDIDATE_PASSWORD"})
        # BI — платформенный, не код решения: та же граница, что dbt (только пароль candidate), без подстановок
        # секретов в literals; пароль передаётся только через ${CLICKHOUSE_CANDIDATE_PASSWORD}
        bi_env = COMPOSE["services"][self.BI_SERVICE]["environment"]
        self.assertEqual(self._env_vars(COMPOSE["services"][self.BI_SERVICE]), {"CLICKHOUSE_CANDIDATE_PASSWORD"})
        self.assertEqual(bi_env["CLICKHOUSE_CANDIDATE_PASSWORD"], "${CLICKHOUSE_CANDIDATE_PASSWORD}")
        for k, v in bi_env.items():
            if k != "CLICKHOUSE_CANDIDATE_PASSWORD":
                self.assertNotRegex(str(v), r"(?i)password|secret|hash|key", f"{k}:подозрение на секрет в literal")
        self.assertFalse(COMPOSE["services"][self.BI_SERVICE].get("ports"), "BI не публикует порты — только через Caddy")
        # ClickHouse нуждается в обоих паролях (users.xml from_env) — это сервер, не код решения
        self.assertEqual(self._env_vars(COMPOSE["services"]["clickhouse"]),
                         {"CLICKHOUSE_CANDIDATE_PASSWORD", "CLICKHOUSE_LOADER_PASSWORD"})
        self.assertEqual(self._env_vars(COMPOSE["services"]["caddy"]), {"LAB_BASIC_AUTH_USER", "LAB_BASIC_AUTH_HASH"})
        self.assertEqual(self._env_vars(COMPOSE["services"]["postgres"]), {"POSTGRES_PASSWORD"})
        # airflow-init — единственный, кто видит пароль ui-пользователя Airflow и роль
        for name in ("airflow-webserver", "airflow-scheduler"):
            self.assertNotIn("AIRFLOW_PASSWORD", self._env_vars(COMPOSE["services"][name]), name)
        self.assertIn("AIRFLOW_PASSWORD", self._env_vars(COMPOSE["services"]["airflow-init"]))

    def test_airflow_init_idempotent_and_no_role_admin(self):
        cmd = " ".join(COMPOSE["services"]["airflow-init"]["command"])
        self.assertIn("airflow db migrate", cmd)
        self.assertIn("users list", cmd, "init не проверяет существование пользователя — повторный up падает")
        self.assertNotRegex(cmd, r"-r Admin\b", "ui-пользователь Airflow не должен быть Admin")
        self.assertIn("$AIRFLOW_ROLE", cmd.replace("$$AIRFLOW_ROLE", "$AIRFLOW_ROLE"))
        self.assertEqual(COMPOSE["services"]["airflow-init"]["restart"], "no")

    def test_airflow_init_migrate_then_sync_perm_then_users_create(self):
        """run3 A2: `airflow db migrate` создаёт таблицы FAB, но не роли (create_db — только Admin/Public),
        поэтому `users create -r User` падал: `User is not a valid role. Valid roles are: [Admin, Public]`.
        Роли Viewer/User/Op создаёт `airflow sync-perm` — он идёт после migrate и до users create.
        Отказ sync-perm НЕ глушится: set -e без `|| true`, без условного запуска — контейнер падает,
        пользователь с непроверенной ролью не создаётся."""
        script = COMPOSE["services"]["airflow-init"]["command"][-1]
        lines = [l.strip() for l in script.splitlines() if l.strip() and not l.strip().startswith("#")]
        self.assertEqual(lines[0], "set -euo pipefail")
        self.assertEqual(lines[1], "airflow db migrate")
        self.assertEqual(lines[2], "airflow sync-perm")
        i_list = lines.index('if airflow users list -o plain 2>/dev/null | grep -qw "$$AIRFLOW_USERNAME"; then')
        self.assertEqual(lines[i_list + 1], "echo \"airflow user '$$AIRFLOW_USERNAME' already exists\"")
        self.assertEqual(lines[i_list + 2], "else")
        self.assertEqual(lines[i_list + 3].replace("\\", "").strip(),
                         "airflow users create -u \"$$AIRFLOW_USERNAME\" -p \"$$AIRFLOW_PASSWORD\" -r \"$$AIRFLOW_ROLE\"")
        self.assertEqual(lines[i_list + 4].strip(), "-f Lab -l Candidate -e lab@example.invalid")
        self.assertEqual(lines[i_list + 5:], ["fi"])
        self.assertNotRegex(script, r"\|\|\s*(true|:)", "отказ команды init подавляется")
        self.assertNotRegex(script, r"(?m)^\s*(if\s+)?airflow sync-perm\b.*;\s*then", "sync-perm запускается условно")
        # $$ в compose — экранирование интерполяции; после раскрытия — обычные переменные контейнера
        self.assertIn("$$AIRFLOW_USERNAME", script, "compose не должен интерполировать секреты в команду init")
        self.assertNotIn("${AIRFLOW_", script, "compose не должен интерполовать значения ${VAR} в команду init")

    def _run_airflow_init(self, fake_airflow, env):
        """Исполняет команду airflow-init из compose реальным bash с fake `airflow` в PATH (без Docker
        и реального Airflow). Возвращает (rc, вызовы CLI). $$VAR → $VAR, как делает compose."""
        cmd = COMPOSE["services"]["airflow-init"]["command"]
        self.assertEqual(cmd[:2], ["bash", "-c"])
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            fake = bindir / "airflow"
            fake.write_text(fake_airflow, encoding="utf-8")
            fake.chmod(0o755)
            log = Path(tmp) / "calls.log"
            r = subprocess.run(["bash", "-c", cmd[2].replace("$$", "$")], capture_output=True, text=True,
                               env={**env, "PATH": f"{bindir}:/usr/bin:/bin", "FAKE_CALLS": str(log)},
                               timeout=60)
            calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return r, calls

    FAKE_AIRFLOW_OK = r"""#!/usr/bin/env bash
# fake airflow CLI: пишет argv в $FAKE_CALLS. Роли появляются только после sync-perm (как в 2.9.3:
# migrate → таблицы FAB без ролей; sync-perm → Admin/Viewer/User/Op/Public). users create без роли падает.
printf '%s\n' "$*" >>"$FAKE_CALLS"
case "$1 $2" in
  "db migrate") exit 0;;
  "sync-perm ") printf '%s\n' Admin Viewer User Op Public >"$FAKE_ROLES"; exit 0;;
  "users list") [[ -s "$FAKE_ROLES" ]] || exit 1; cat "$FAKE_ROLES.user" 2>/dev/null; exit 0;;
  "users create")
    role="$(printf '%s\n' "$@" | sed -n '/^-r$/{n;p}')"
    grep -qx -- "$role" "$FAKE_ROLES" 2>/dev/null || { echo "$role is not a valid role. Valid roles are: [Admin, Public]" >&2; exit 1; }
    printf '%s\n' "$FAKE_USER" >"$FAKE_ROLES.user"; echo "user created with role $role"; exit 0;;
  *) echo "fake airflow: unknown command $*" >&2; exit 2;;
esac
"""

    def test_airflow_init_bootstraps_roles_before_user_with_fake_cli(self):
        """Первый запуск: migrate → sync-perm → users list (пусто) → users create -r User (роль уже есть).
        Повторный запуск: тот же порядок, users create НЕ вызывается (идемпотентность).
        Отказ sync-perm (rc 3): users create не вызывается, init падает с кодом 3 — отказ не глушится,
        непривилегированный пользователь не создаётся с непроверенной ролью."""
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp)
            env = {"AIRFLOW_USERNAME": "candidate", "AIRFLOW_PASSWORD": "pazz-word", "AIRFLOW_ROLE": "User",
                   "FAKE_ROLES": str(st / "roles"), "FAKE_USER": "candidate"}
            r, calls = self._run_airflow_init(self.FAKE_AIRFLOW_OK, env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(calls, ["db migrate", "sync-perm", "users list -o plain",
                                     "users create -u candidate -p pazz-word -r User -f Lab -l Candidate -e lab@example.invalid"])
            self.assertEqual((st / "roles").read_text().split(), ["Admin", "Viewer", "User", "Op", "Public"])
            # повторный up: пользователь есть — sync-perm и migrate выполняются, users create не вызывается
            r2, calls2 = self._run_airflow_init(self.FAKE_AIRFLOW_OK, env)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(calls2, ["db migrate", "sync-perm", "users list -o plain"])
            self.assertIn("already exists", r2.stdout)
            # отказ sync-perm: падает ДО users create, rc синхронизации проходит наружу
            broken = self.FAKE_AIRFLOW_OK.replace('printf \'%s\\n\' Admin Viewer User Op Public >"$FAKE_ROLES"; exit 0;;',
                                                  'echo "sync-perm failed" >&2; exit 3;;')
            self.assertNotEqual(broken, self.FAKE_AIRFLOW_OK, "fake не изменён")
            (st / "roles").unlink()
            r3, calls3 = self._run_airflow_init(broken, env)
            self.assertEqual(r3.returncode, 3, (r3.stdout, r3.stderr))
            self.assertEqual(calls3, ["db migrate", "sync-perm"], "после отказа sync-perm users create не вызывается")
            self.assertIn("sync-perm failed", r3.stderr)

    def test_airflow_role_default_stays_user(self):
        """Ведущий: default роли НЕ повышается до Admin — это было бы повышением привилегий вместо
        исправления инициализации. compose/lab.sh/.env.example — везде User."""
        self.assertEqual(COMPOSE["services"]["airflow-init"]["environment"]["AIRFLOW_ROLE"], "${AIRFLOW_ROLE:-User}")
        self.assertRegex(LAB_SH.read_text(encoding="utf-8"), r'(?m)^\s+secrets\+="AIRFLOW_ROLE=\$\{AIRFLOW_ROLE:-User\}"\$\'\\n\'$')
        self.assertRegex((HERE / ".env.example").read_text(encoding="utf-8"), r"(?m)^AIRFLOW_ROLE=User$")

    def test_airflow_shares_dags_and_logs_volumes(self):
        ws, sch = COMPOSE["services"]["airflow-webserver"], COMPOSE["services"]["airflow-scheduler"]
        for svc in (ws, sch):
            vols = svc["volumes"]
            self.assertTrue(any(v.endswith(":/opt/airflow/dags") or v.endswith(":/opt/airflow/dags:ro") for v in vols), vols)
            self.assertIn("airflow-logs:/opt/airflow/logs", vols, "общие logs scheduler/webserver отсутствуют")
        self.assertIn("airflow-logs", COMPOSE["volumes"])

    def test_solution_paths_dag_and_dbt_are_separate_volumes(self):
        vols = COMPOSE["volumes"]
        self.assertIn("solution-dags", vols)
        self.assertIn("solution-dbt", vols)
        dbt_v = [v for v in COMPOSE["services"]["dbt"]["volumes"] if v.endswith(":/solution")][0]
        self.assertTrue(dbt_v.startswith("${LAB_SOLUTION_DBT:-solution-dbt}"), dbt_v)
        # ревью круга 2, п.3: LAB_SOLUTION_DAGS обещан в README — compose должен его использовать у обоих
        # сервисов Airflow, а не только именованный том
        for name in ("airflow-webserver", "airflow-scheduler"):
            dag_v = [v for v in COMPOSE["services"][name]["volumes"] if ":/opt/airflow/dags" in v][0]
            self.assertTrue(dag_v.startswith("${LAB_SOLUTION_DAGS:-solution-dags}:/opt/airflow/dags"), (name, dag_v))

    def test_yaml_merge_keys_single_per_mapping(self):
        """Ревью круга 2, п.1: в environment webserver/scheduler было два одинаковых ключа `<<`.
        PyYAML (YAML 1.1) при safe_load оставляет последний и МОЛЧА теряет первый — реальным парсером
        проверяем, что окружение scheduler/webserver содержит и переменные Airflow, и пароль candidate."""
        raw = (HERE / "compose.yml").read_text(encoding="utf-8")
        self.assertNotRegex(raw, r"<<: \*airflow-env\n\s+<<: \*solution-env", "два ключа << в одном mapping")
        for name in ("airflow-webserver", "airflow-scheduler"):
            env = COMPOSE["services"][name]["environment"]
            self.assertIn("CLICKHOUSE_CANDIDATE_PASSWORD", env, f"{name}: потерян solution-env")
            self.assertIn("AIRFLOW__CORE__SQL_ALCHEMY_CONN", env, f"{name}: потерян airflow-env")
            self.assertEqual(env["CLICKHOUSE_CANDIDATE_PASSWORD"], "${CLICKHOUSE_CANDIDATE_PASSWORD}")

    def test_healthchecks_for_every_long_running_service(self):
        """Ревью круга 2, п.4: health не проверял scheduler и caddy — частично сломанный runtime выдавался
        за готовый. У каждого долгоживущего сервиса — healthcheck; lab.sh health ждёт их все."""
        for name in ("clickhouse", "postgres", "airflow-webserver", "airflow-scheduler", "bi", "caddy"):
            self.assertIn("healthcheck", COMPOSE["services"][name], f"{name}: нет healthcheck")
        bi_hc = " ".join(COMPOSE["services"]["bi"]["healthcheck"]["test"])
        self.assertIn("/healthz", bi_hc, "BI healthcheck не по /healthz")
        sched = COMPOSE["services"]["airflow-scheduler"]["healthcheck"]["test"]
        self.assertIn("SchedulerJob", " ".join(sched), "scheduler: healthcheck не по heartbeat SchedulerJob")
        lab_sh = LAB_SH.read_text(encoding="utf-8")
        m = re.search(r"^HEALTH_SERVICES=\(([^)]*)\)", lab_sh, re.M)
        self.assertTrue(m, "lab.sh: нет списка HEALTH_SERVICES")
        self.assertEqual(sorted(m.group(1).split()),
                         ["airflow-scheduler", "airflow-webserver", "bi", "caddy", "clickhouse", "postgres"])

    def test_dbt_image_has_explicit_entrypoint(self):
        """Ревью круга 2, п.3: если базовый образ имеет ENTRYPOINT dbt, `compose run dbt dbt debug` даст
        `dbt dbt debug`. Платформа задаёт однозначный entrypoint (пустой) и CMD по умолчанию."""
        df = (HERE / "images" / "Dockerfile.dbt").read_text(encoding="utf-8")
        self.assertRegex(df, r"(?m)^ENTRYPOINT \[\]$", msg="Dockerfile.dbt: ENTRYPOINT должен быть пустым (однозначно)")
        self.assertRegex(df, r"(?m)^CMD \[\"dbt\", \"--help\"\]$", msg="Dockerfile.dbt: CMD по умолчанию")
        self.assertIn("WORKDIR /platform", df, "dbt ищет dbt_project.yml в рабочем каталоге — это /platform")

    def test_dbt_image_base_exists_and_pins_core_and_adapter(self):
        """Живой прогон A2 (круг 4): `FROM ghcr.io/dbt-labs/dbt-core:1.8.4` не существует upstream — build.log
        `not found`, build рецепта упал на первом образе, остальное не собиралось. Контракт: база — существующий
        python:3.12-slim, который платформа уже использует (Dockerfile.loader, runtime-stage bi/Dockerfile);
        ядро и адаптер закреплены ЯВНО обеими версиями и ставятся при сборке образа (не в рантайме)."""
        df = (HERE / "images" / "Dockerfile.dbt").read_text(encoding="utf-8")
        code = "\n".join(l for l in df.splitlines() if not l.lstrip().startswith("#"))
        froms = re.findall(r"(?m)^FROM\s+(\S+)", code)
        self.assertEqual(froms, ["python:3.12-slim"], "единственная база dbt — существующий python:3.12-slim")
        self.assertNotRegex(code, r"ghcr\.io|dbt-labs", "несуществующий upstream-образ dbt-labs — доказано build.log A2")
        # обе зависимости — в одном RUN установки при сборке, версии закреплены, без диапазонов и без latest
        installs = re.findall(r'(?m)^RUN python -m pip install --no-cache-dir (.+?) \\$', code)
        self.assertEqual(len(installs), 1, "ровно одна установка pip при сборке образа")
        pkgs = re.findall(r'"([a-z-]+)==([0-9.]+)"', installs[0])
        self.assertEqual(pkgs, [("dbt-core", "1.8.4"), ("dbt-clickhouse", "1.8.4")], "ядро и адаптер закреплены")
        self.assertNotRegex(code, r"pip install[^\n]*(?:>=|~=|latest|[^=]==[^0-9])", "без диапазонов/latest")
        # установка — только от root до USER dbt; ENTRYPOINT/WORKDIR/пользователь и профиль — после
        self.assertLess(code.index("pip install"), code.index("USER dbt"), "pip install только на этапе сборки от root")
        self.assertEqual(code.count("pip install"), 1, "в рантайме/после USER dbt установок нет")
        # тег локального образа в compose/.env соответствует закреплённой версии ядра
        env = (HERE / ".env.example").read_text(encoding="utf-8")
        tag = re.search(r"(?m)^DBT_IMAGE=neral-lab/dbt:([0-9.]+)$", env)
        self.assertIsNotNone(tag, "DBT_IMAGE в .env.example — локальный тег neral-lab/dbt:<версия>")
        self.assertEqual(tag.group(1), "1.8.4", "тег образа соответствует dbt-core==1.8.4")
        self.assertIn("${DBT_IMAGE:-neral-lab/dbt:1.8.4}", COMPOSE["services"]["dbt"]["image"])

    def test_dbt_image_installs_git_for_required_dependencies_check(self):
        """Живой run6 на A2: `lab.sh dbt debug` завершался кодом 1 на проверке обязательных
        зависимостей (`Required dependencies: - git [ERROR]`) при OK подключении к ClickHouse — в
        образе не было git, хотя README предлагает кандидату `dbt debug`. git ставится apt при сборке
        образа (до USER dbt), в рантайме установок нет."""
        df = (HERE / "images" / "Dockerfile.dbt").read_text(encoding="utf-8")
        code = "\n".join(l for l in df.splitlines() if not l.lstrip().startswith("#"))
        self.assertRegex(code, r"apt-get install -y --no-install-recommends git",
                         "Dockerfile.dbt: git не ставится — `dbt debug` падает на Required dependencies")
        self.assertLess(code.index("install -y --no-install-recommends git"), code.index("USER dbt"),
                        "git — при сборке образа, до непривилегированного пользователя")
        self.assertIn("rm -rf /var/lib/apt/lists/*", code, "списки apt не остаются в образе")

    def test_dbt_image_user_creation_without_ambiguous_operators(self):
        """Задание круга 4: groupadd/useradd без двусмысленного `|| … &&` (приоритет && выше || — ветка читалась
        неоднозначно). Пользователь dbt создаётся явно: группа, затем пользователь в ней, домашний каталог."""
        df = (HERE / "images" / "Dockerfile.dbt").read_text(encoding="utf-8")
        code = "\n".join(l for l in df.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r"getent|\|\|", "нет ветвления по существованию пользователя через `||`")
        m = re.search(r"groupadd --system dbt \\\n\s*&& useradd --system --gid dbt --home-dir /home/dbt --shell /bin/bash dbt", code)
        self.assertIsNotNone(m, "groupadd, затем useradd --gid dbt (как в Dockerfile.loader), без ||")
        self.assertLess(code.index("groupadd --system dbt"), code.index("useradd"), "группа создаётся до пользователя")
        self.assertIn("chown -R dbt:dbt /home/dbt /solution", code, "домашний каталог и том решения принадлежат dbt")

    def test_dbt_has_minimal_project_and_platform_user(self):
        """dbt debug без dbt_project.yml падает: технический проект (без моделей) должен быть."""
        proj = yaml.safe_load((HERE / "dbt" / "dbt_project.yml").read_text(encoding="utf-8"))
        self.assertEqual(proj["profile"], "lab")
        self.assertFalse((HERE / "dbt" / "models").exists(), "модели решения в платформе быть не должно")
        df = (HERE / "images" / "Dockerfile.dbt").read_text(encoding="utf-8")
        self.assertIn("USER dbt", df, "образ dbt не переключается на непривилегированного пользователя")
        self.assertIn("useradd", df, "пользователь dbt не создаётся в образе")
        self.assertNotIn("dbt deps", df, "dbt deps в рантайме запрещён")

    def test_caddy_publishes_8080_and_8081_on_loopback_only(self):
        ports = COMPOSE["services"]["caddy"]["ports"]
        # defaults — штатный стенд; для локального прогона хост-порты переопределяются env
        # (рецепт lab/runtime/local-run.md), внутри контейнера остаются 8080/8081.
        self.assertEqual(sorted(ports), ["127.0.0.1:${LAB_AIRFLOW_RESERVE_PORT:-8081}:8081",
                                        "127.0.0.1:${LAB_HTTP_PORT:-8080}:8080"])
        caddyfile = (HERE / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn(":8081", caddyfile)
        self.assertIn("/airflow/*", caddyfile, "Airflow UI должен быть доступен по префиксу /airflow")
        # BI публикуется только по префиксу /bi (handle_path снимает префикс — сервис знает пути без него),
        # Authorization страницы задания в BI не передаётся
        m_bi = re.search(r"handle_path /bi/\* \{\n\s*reverse_proxy bi:8090 \{\n\s*header_up -Authorization\n\s*\}\n\s*\}", caddyfile)
        self.assertTrue(m_bi, "Caddyfile: нет маршрута /bi/* → bi:8090 без Authorization")
        self.assertEqual(caddyfile.count("reverse_proxy bi:"), 1, "BI published more than once")
        # ClickHouse: Authorization basic-auth страницы задания не доходит до сервера вместе с
        # X-ClickHouse-* — ClickHouse 24.8 отвечает 516 AUTHENTICATION_FAILED на оба вида авторизации
        # сразу (дефект живого прогона B2)
        m_ch = re.search(r"handle_path /clickhouse/\* \{\n\s*reverse_proxy clickhouse:8123 \{\n\s*header_up -Authorization\n\s*\}\n\s*\}",
                         caddyfile)
        self.assertTrue(m_ch, "Caddyfile: /clickhouse/* → clickhouse:8123 без header_up -Authorization")
        # :8081 — только Airflow, без BI (делим по началу блока :8081, а не по первому упоминанию порта:
        # порт называется и в шапке Caddyfile)
        self.assertIn("\n:8081 {", caddyfile, "Caddyfile: нет блока :8081")
        self.assertNotIn("bi:8090", caddyfile.split("\n:8081 {")[1], "BI не должен публиковаться на 8081")

    def test_airflow_base_url_carries_public_prefix_and_caddy_does_not_strip_it(self):
        """Живой run7 на A2: при base_url без пути Airflow отвечал на снятый Caddy `/login`
        редиректом `308 http://127.0.0.1:8080/login/` — без префикса, и клиент получал 404 корня Caddy.
        Поэтому base_url включает /airflow, а маршрут Caddy — `handle` без снятия префикса; healthcheck
        webserver проверяет тот же базовый путь (иначе healthy не значит «UI отвечает»)."""
        ws = COMPOSE["services"]["airflow-webserver"]
        self.assertEqual(ws["environment"]["AIRFLOW__WEBSERVER__BASE_URL"],
                         "${AIRFLOW_BASE_URL:-http://127.0.0.1:8080/airflow}")
        self.assertIn("/airflow/health", " ".join(ws["healthcheck"]["test"]),
                      "healthcheck webserver должен идти по base_url-пути Airflow")
        caddyfile = (HERE / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("handle /airflow/* {", caddyfile, "Caddy не снимает префикс /airflow")
        self.assertNotIn("handle_path /airflow/*", caddyfile,
                         "handle_path снимает /airflow — редиректы Airflow уйдут за пределы префикса")

    def test_airflow_takes_forwarded_scheme_from_the_https_entry(self):
        """Внешний вход терминирует TLS, а соединение до Caddy ВМ — plain HTTP: без ProxyFix Airflow
        строит абсолютные 308 по схеме соединения (http), и HTTPS-вход уводит браузер на http://.
        Проверяется только конфигурация (какие заголовки дойдут до Airflow) — реальные редиректы и
        вход проверяются браузером на стенде (lab/deploy/entry.md)."""
        ws = COMPOSE["services"]["airflow-webserver"]
        self.assertEqual(ws["environment"]["AIRFLOW__WEBSERVER__ENABLE_PROXY_FIX"], "True",
                         "Airflow должен читать forwarded-схему (ProxyFix), иначе 308 уйдут на http")
        caddyfile = (HERE / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        # Матчер — только path + входной X-Forwarded-Proto: IP-матчер в контейнере не сработал бы:
        # туннель приходит на опубликованный 127.0.0.1:8080 хоста, а Caddy видит bridge gateway.
        entry_route = re.search(
            r"@airflow_via_entry \{\n\s*path /airflow/\*\n"
            r"\s*header X-Forwarded-Proto https\n\s*\}\n\s*handle @airflow_via_entry \{\n"
            r"\s*reverse_proxy airflow-webserver:8080 \{\n\s*header_up -Authorization\n"
            r"\s*header_up X-Forwarded-Proto https\n", caddyfile)
        self.assertTrue(entry_route, "Caddyfile: схема https от входа не передаётся Airflow явно")
        self.assertNotRegex(caddyfile, r"(?m)^\s*remote_ip\s",
                            "IP-матчер не соответствует Docker bridge: схема выбирается по path+заголовку")
        fallback = re.search(r"handle /airflow/\* \{\n(.*?)\n\t\}", caddyfile, re.S)
        self.assertTrue(fallback, "Caddyfile: нет маршрута /airflow/* для прямых запросов")
        self.assertNotIn("X-Forwarded-Proto", fallback.group(1),
                         "прямой http-запрос на 127.0.0.1:8080 не должен получать схему https")

    def test_env_example_has_no_secret_values(self):
        for line in (HERE / ".env.example").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.endswith("_IMAGE") or k == "AIRFLOW_ROLE":  # роль по умолчанию — не секрет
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

    def test_background_schedule_pool_fits_container_pids_limit(self):
        """Пул фоновых задач ClickHouse должен укладываться в pids_limit контейнера.

        Живой прогон A2 (clickhouse 24.8.14.39, pids_limit 256 из compose.yml x-limits): с дефолтным
        background_schedule_pool_size=512 сервер падал при каждом старте (`BackgroundSchedulePool:
        Couldn't get 512 threads from global thread pool: Not enough threads` → сигнал 6, `restarting`),
        на простое занимал ~670 потоков; с пулом 64 — стартовал, pids.current=222. Контракт: пул задан явно
        и заметно меньше pids_limit, иначе конфиг и лимит контейнера расходятся (дефект живого прогона B2)."""
        pool = self.config.find("background_schedule_pool_size")
        self.assertIsNotNone(pool, "config.xml: нет background_schedule_pool_size")
        limit = int(COMPOSE["services"]["clickhouse"]["pids_limit"])
        self.assertGreater(int(pool.text), 0)
        self.assertLessEqual(int(pool.text), 64, f"пул {pool.text} потоков не влезает в pids_limit {limit}")
        self.assertLess(int(pool.text), limit, f"пул {pool.text} потоков не меньше pids_limit {limit}")


class AssignmentPageTest(unittest.TestCase):
    """Статическая страница задания (#37 блок 2a, FR-12/ADR-029): корень :8080 отдаёт index.html из
    каталога state, который init создаёт и compose монтирует read-only; фиксированного 404 больше нет."""

    def test_caddy_serves_page_from_state_under_basic_auth(self):
        caddyfile = (HERE / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        root_block = caddyfile.split("\n:8080 {", 1)[1].split("handle_path /clickhouse/*", 1)[0]
        self.assertIn("import lab_auth", root_block, "страница задания не под basic-auth")
        self.assertIn("root * /srv/page", root_block, "корень Caddy не смотрит в каталог страницы")
        self.assertIn("file_server", root_block, "корень Caddy не отдаёт файл страницы")
        self.assertIn("handle {\n\t\troot * /srv/page\n\t\tfile_server", root_block)
        self.assertIn('header Cache-Control "no-store"', root_block)
        self.assertIn('handle /candidate-credentials.json {', root_block)
        self.assertIn('handle /.* {\n\t\trespond 404', root_block)

    def test_diagnostics_only_named_artifacts_under_existing_auth(self):
        caddyfile = (HERE / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        root_block = caddyfile.split("\n:8080 {", 1)[1].split("handle_path /clickhouse/*", 1)[0]
        block = root_block.split("handle /diagnostics/* {", 1)[1].split("# Temporary", 1)[0]
        self.assertIn("route {", block)
        self.assertIn("@diagnostic_artifact path_regexp", block)
        self.assertIn("handle @diagnostic_artifact", block)
        self.assertIn("header Content-Type \"application/json\"", block)
        self.assertIn("respond 404", block)
        self.assertIn("import lab_auth", root_block)
        self.assertIn('header Cache-Control "no-store"', root_block)
        self.assertIn(r"^/diagnostics/(manifest\.json|[0-9a-f]{32}-manifest\.json|[0-9a-f]{32}-[a-z-]+-[0-9]+\.json)$", block)

    def test_compose_mounts_page_directory_read_only(self):
        caddy = COMPOSE["services"]["caddy"]
        mounts = [v for v in caddy["volumes"] if str(v).endswith(":/srv/page:ro")]
        self.assertEqual(len(mounts), 1, caddy["volumes"])
        self.assertIn("${LAB_PAGE_DIR:-./state/page}", mounts[0],
                      "страница монтируется из каталога state (LAB_PAGE_DIR) с тем же default")
        # новых портов страница не добавляет
        self.assertEqual(sorted(caddy["ports"]), ["127.0.0.1:${LAB_AIRFLOW_RESERVE_PORT:-8081}:8081",
                                                   "127.0.0.1:${LAB_HTTP_PORT:-8080}:8080"])

    def test_lab_sh_passes_page_dir_to_compose(self):
        lab = LAB_SH.read_text(encoding="utf-8")
        self.assertIn("export LAB_PAGE_DIR=${LAB_PAGE_DIR:-$STATE/page}", lab,
                      "lab.sh должен выставлять путь страницы для compose (default верен только для ./state)")
        self.assertIn('mkdir -p "$LAB_PAGE_DIR"', lab, "init не создаёт каталог страницы")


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
                    ["sql", "SELECT 1"], ["destroy"], ["status"],
                    ["render-page", "--task", "t", "--gitea-state", "g", "--gitea-url", "u"]):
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

    def test_reset_raw_larch_case_uses_prepared_dataset_and_own_db(self):
        """#37 блок 1: raw demo-сценария Larch Valley грузится штатной командой runtime. `--case
        larch_valley` выбирает подготовленный набор state/dataset-larch-valley и базу larch_valley;
        без --case остаётся прежний retail_small (state/dataset, база retail). Набор retail не
        трогается, права набора Larch Valley нормализуются как у основного."""
        import json

        self._make_state()
        self._fake_ps_healthy()
        larch = self.state / "dataset-larch-valley"
        larch.mkdir()
        (larch / "manifest.json").write_text(json.dumps(
            {"case": "larch_valley", "tables": {"dim_date": {"rows": 1}, "fact_sale": {"rows": 1}}}))
        # предупреждение без --yes: имена таблиц берутся из manifest набора, docker не вызывается
        r = self.run_lab("reset-raw", "--case", "larch_valley")
        self.assertEqual(r.returncode, 2)
        self.assertIn("базы larch_valley", r.stdout)
        self.assertIn("dim_date fact_sale", r.stdout)
        self.assertEqual(self.argv_calls(), [])
        # загрузка: выбранный набор и база, retail-набор не перегенерируется
        r = self.run_lab("reset-raw", "--yes", "--case=larch_valley")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = [c for c in self.argv_calls() if c and c[0] == "run"]
        self.assertEqual(len(run), 1, run)
        self.assertIn("CLICKHOUSE_DB=larch_valley", run[0])
        self.assertIn("CLICKHOUSE_USER=lab_loader", run[0])
        self.assertIn(f"{larch}:/dataset:ro", run[0])
        self.assertNotIn(f"{self.state / 'dataset'}:/dataset:ro", run[0], "смонтирован набор retail")
        self.assertNotIn("s3cret-loader", "\0".join(run[0]), "пароль загрузчика в argv хоста")
        self.assertEqual((self.state / "dataset" / "manifest.json").read_text(), "{}")

    def test_reset_raw_refuses_larch_case_without_prepared_dataset(self):
        """Нет подготовленного набора Larch Valley — явный отказ с указанием, откуда взять команду
        подготовки (генерация требует зависимостей demo и в runtime не выполняется)."""
        self._make_state()
        self._fake_ps_healthy()
        r = self.run_lab("reset-raw", "--yes", "--case", "larch_valley")
        self.assertEqual(r.returncode, 1)
        self.assertIn("dataset-larch-valley", r.stderr)
        self.assertIn("lab/docs/larch-dataset.md", r.stderr)
        self.assertEqual(self.argv_calls(), [])

    def test_reset_raw_refuses_unknown_case(self):
        self._make_state()
        r = self.run_lab("reset-raw", "--yes", "--case", "mystery")
        self.assertEqual(r.returncode, 1)
        self.assertIn("неизвестный набор", r.stderr)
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

    def _fake_ps_healthy(self):
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && printf healthy; exit 0'))

    def test_sql_runs_loader_image_sql_mode_via_stdin_not_argv(self):
        """Ревью круга 3, п.1: sql писал фиксированные /tmp/lab-sql.{conf,body} внутри контейнера ClickHouse
        (wget их не удалял, параллельные вызовы смешивались; BusyBox wget может не знать --config).
        Теперь: одноразовый контейнер образа загрузчика, режим `sql`, SQL — по stdin; в argv хоста нет ни
        SQL, ни пароля; контейнеру — ТОЛЬКО пароль candidate (не lab_loader, не admin)."""
        self._make_state()
        r = self.run_lab("sql", "SELECT 'literal-secret' FROM t")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.argv_calls()
        self.assertFalse([c for c in calls if "exec" in c], calls)
        run = [c for c in calls if c and c[0] == "run"]
        self.assertEqual(len(run), 1, calls)
        run = run[0]
        self.assertEqual(run[-2:], ["neral-lab/loader:1", "sql"], "после образа — только режим sql")
        flat = "\0".join(run)
        for secret in ("s3cret-candidate", "s3cret-loader", "pw-postgres-s3cret", "ap-s3cret", "JDJh"):
            self.assertNotIn(secret, flat, "секрет в argv хоста")
        self.assertNotIn("literal-secret", flat, "SQL не должен идти аргументом")
        self.assertNotIn("bash -c", flat, "скрипт с подстановкой пароля в argv")
        self.assertNotIn("sh", run, "sh -c внутри контейнера ClickHouse больше не используется")
        self.assertIn("-i", run, "stdin контейнеру")
        self.assertIn("--rm", run, "одноразовый контейнер удаляется")
        # --env-file → /dev/fd (process substitution): только одна строка CLICKHOUSE_CANDIDATE_PASSWORD
        i = run.index("--env-file") + 1
        self.assertTrue(run[i].startswith("/dev/fd/"), run[i])
        self.assertNotIn("CLICKHOUSE_LOADER_PASSWORD", flat, "sql не должен получать пароль загрузчика")
        self.assertIn("CLICKHOUSE_HOST=clickhouse", run)

    def test_sql_client_executes_with_fake_http_no_leftover_secret_not_in_argv(self):
        """Ревью круга 3, п.1: сам клиент (images/loader_entry.py, режим sql) исполняется с fake HTTP:
        SQL доходит до сервера телом POST от candidate, пароль — только в header (не в URL), argv
        процесса не содержит ни SQL, ни пароля; на диск клиент ничего не пишет (файлы в cwd/temp нет).
        Отказ HTTP — код 1 и тело ошибки, без traceback."""
        entry = HERE / "images" / "loader_entry.py"
        fake_srv = self.tmp / "fake_urlopen.py"
        # fake urlopen: запрос (URL, метод, заголовки, тело) пишет в JSON-файл (FAKE_CAPTURE), отвечает кодом FAKE_STATUS.
        # Request.headers хранит имена capitalized (X-ClickHouse-Key → X-clickhouse-key) — ищем без учёта регистра.
        fake_srv.write_text(
            "import io, json, os, pathlib, urllib.error\n"
            "def urlopen(req, timeout=None):\n"
            "    h = {k.lower(): v for k, v in req.headers.items()}\n"
            "    pathlib.Path(os.environ['FAKE_CAPTURE']).write_text(json.dumps({'url': req.full_url, 'method': req.method,\n"
            "        'user': h.get('x-clickhouse-user'), 'key': h.get('x-clickhouse-key'),\n"
            "        'body': req.data.decode()}))\n"
            "    status = int(os.environ['FAKE_STATUS'])\n"
            "    if status != 200:\n"
            "        raise urllib.error.HTTPError(req.full_url, status, 'err', {}, io.BytesIO(b'DB::Exception: table t missing'))\n"
            "    class R:\n"
            "        def __init__(s): s.status = 200\n"
            "        def read(s): return b'1\\n'\n"
            "        def __enter__(s): return s\n"
            "        def __exit__(s, *a): return False\n"
            "    return R()\n")
        for status, rc in ((200, 0), (404, 1)):
            with self.subTest(status=status):
                captured = self.tmp / f"req-{status}.json"
                workdir = self.tmp / f"work-{status}"
                workdir.mkdir()
                argv_file = self.tmp / f"argv-{status}.txt"
                runner = self.tmp / f"run-{status}.py"
                # запускчик: подменяет urllib.request.urlopen fake-модулем, сохраняет argv ПРОЦЕССА (клиент видит
                # [loader_entry.py, 'sql']), запускает loader_entry.py как __main__ с stdin теста
                runner.write_text(
                    "import pathlib, runpy, sys\n"
                    "pathlib.Path(" + repr(str(argv_file)) + ").write_bytes(b'\\0'.join(a.encode() for a in sys.argv[1:]))\n"
                    # в образе lab/gen лежит в /app/gen (его туда кладёт Dockerfile.loader); в тесте — реальный каталог
                    "sys.path.append(" + repr(str(HERE.parent / 'gen')) + ")\n"
                    "sys.path.insert(0, " + repr(str(fake_srv.parent)) + ")\n"
                    "import fake_urlopen\n"
                    "import urllib.request\n"
                    "urllib.request.urlopen = fake_urlopen.urlopen\n"
                    "sys.argv = [" + repr(str(entry)) + ", 'sql']\n"
                    "runpy.run_path(sys.argv[0], run_name='__main__')\n")
                sql = "SELECT 'literal-secret' FROM t"
                env = {"CLICKHOUSE_CANDIDATE_PASSWORD": "s3cret-candidate", "CLICKHOUSE_HOST": "clickhouse",
                       "HOME": str(workdir), "TMPDIR": str(workdir), "FAKE_CAPTURE": str(captured), "FAKE_STATUS": str(status)}
                r = subprocess.run([sys.executable, "-I", str(runner), str(entry), "sql"], input=sql.encode(),
                                   capture_output=True, env=env, cwd=workdir, timeout=60)
                self.assertEqual(r.returncode, rc, r.stderr)
                captured_req = json.loads(captured.read_text())
                self.assertEqual(captured_req["body"], sql, "SQL не дошёл до сервера телом запроса")
                self.assertEqual(captured_req["method"], "POST")
                self.assertEqual(captured_req["user"], "candidate")
                self.assertEqual(captured_req["key"], "s3cret-candidate", "пароль не в header — клиент не работает")
                self.assertNotIn("s3cret-candidate", captured_req["url"], "пароль в URL")
                self.assertIn(":8123/", captured_req["url"])
                # argv клиента — только путь и режим; stdout/stderr и диск — без пароля
                self.assertEqual(argv_file.read_bytes().split(b"\0"), [str(entry).encode(), b"sql"])
                # вывод процесса — bytes (capture_output без text=True): декодируем один раз, проверки те же
                out, err = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
                self.assertNotIn("s3cret-candidate", out + err)
                self.assertNotIn("s3cret-candidate", "".join(p.read_text(errors='replace') for p in workdir.iterdir() if p.is_file()))
                self.assertEqual([p.name for p in workdir.iterdir()], [], "клиент оставил файлы (leftover)")
                if rc == 0:
                    self.assertEqual(out, "1\n")
                else:
                    self.assertIn("DB::Exception", out, "тело ошибки ClickHouse — в вывод")
                    self.assertIn("sql: HTTP 404", err)
                    self.assertNotIn("Traceback", err, "traceback при отказе HTTP")

    def test_loader_connects_with_default_database_before_creating_target(self):
        """Живой run6 на A2 (`lab.sh reset-raw --yes`, первая загрузка): DSN загрузчика выбирал базу
        `retail` — clickhouse-driver делает `USE retail` при подключении, и загрузка падала
        `Code: 81 UNKNOWN_DATABASE: Database retail does not exist` ДО того, как `load_dataset` её
        создаст (`CREATE DATABASE IF NOT EXISTS`). Соединение — с текущей базой `default`; база
        загрузки передаётся в load_dataset явно, пароль остаётся только в DSN в памяти процесса."""
        entry = HERE / "images" / "loader_entry.py"
        fake = self.tmp / "fake_gen"
        fake.mkdir()
        capture = self.tmp / "load.json"
        # fake loader B1: фиксирует DSN подключения и аргументы load_dataset (в образе — код lab/gen)
        (fake / "loader.py").write_text(
            "import json, os, pathlib\n"
            "CAPTURE = pathlib.Path(os.environ['FAKE_CAPTURE'])\n"
            "def _save(**kw):\n"
            "    data = json.loads(CAPTURE.read_text()) if CAPTURE.exists() else {}\n"
            "    data.update(kw)\n"
            "    CAPTURE.write_text(json.dumps(data))\n"
            "def connect(dsn):\n"
            "    _save(dsn=dsn)\n"
            "    return object()\n"
            "def load_dataset(client, dataset, db):\n"
            "    _save(db=db, dataset=str(dataset))\n"
            "    return {'manifest': {'case': 'retail_small', 'seed': 42, 'generator_version': 'test'},\n"
            "            'counts': {'raw_order': 3}}\n")
        runner = self.tmp / "run-load.py"
        # fake loader важнее lab/gen в sys.path (путь /app/gen из образа здесь не существует)
        runner.write_text(
            "import runpy, sys\n"
            "sys.path.insert(0, " + repr(str(fake)) + ")\n"
            "sys.argv = [" + repr(str(entry)) + "]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        dataset = self.tmp / "dataset"
        dataset.mkdir()
        env = {"CLICKHOUSE_LOADER_PASSWORD": "s3cret/loader", "CLICKHOUSE_HOST": "clickhouse",
               "CLICKHOUSE_DB": "retail", "LOADER_DATASET": str(dataset), "FAKE_CAPTURE": str(capture),
               "PATH": os.environ["PATH"]}
        r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        got = json.loads(capture.read_text())
        from urllib.parse import unquote, urlsplit
        u = urlsplit(got["dsn"])
        self.assertEqual(u.path.strip("/"), "default",
                         "DSN выбирает базу загрузки до её создания (USE при connect → Code 81)")
        self.assertEqual((u.hostname, u.port, u.username), ("clickhouse", 9000, "lab_loader"))
        self.assertEqual(unquote(u.password), "s3cret/loader", "пароль загрузчика не в DSN или не экранирован")
        self.assertEqual(got["db"], "retail", "база загрузки не передана в load_dataset")
        self.assertEqual(got["dataset"], str(dataset))
        self.assertNotIn("s3cret/loader", r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace"))
        self.assertIn("загружено: база retail", r.stdout.decode("utf-8", "replace"))

    def test_dotenv_q_refuses_apostrophe_without_random_substitution(self):
        """Ревью круга 3, п.3: dotenv_q при апострофе в значении подставляла случайную замену (для bcrypt —
        неверный хеш). Теперь — явный отказ кодом 1 без печати значения."""
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
        self.env["FAKE_BCRYPT"] = "$2y$05$abc'defghijklmnopqrstuv"
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("апостроф", r.stderr)
        self.assertNotIn("abc'defghij", r.stdout + r.stderr, "значение с апострофом напечатано")
        self.assertFalse((self.state / "secret.env").exists(), "отказ должен быть до записи secret.env (атомарность)")

    def test_bi_builder_prepares_writable_vite_temp_dir_for_uid_10001(self):
        """Живой run7 на A2: bi-deploy падал на сборке frontend — `EACCES ... open
        '/platform/node_modules/.vite-temp/vite.config.mjs.timestamp-….mjs'`: vite бандлит ESM-конфиг во
        временный файл рядом с конфигом сборки, а node_modules в образе root-овый, сборка идёт от uid 10001
        без CAP_DAC_OVERRIDE. Каталог `.vite-temp` обязан принадлежать bi в образе builder (сами зависимости
        при этом остаются root-овыми — сборка решения их только читает)."""
        df = (BI / "Dockerfile").read_text(encoding="utf-8")
        builder = df.split("FROM python:3.12-slim AS runtime")[0]
        self.assertIn("/platform/node_modules/.vite-temp", builder, "builder не готовит каталог .vite-temp vite")
        self.assertRegex(builder, r"chown bi:bi [^\n]*/platform/node_modules/\.vite-temp",
                         "каталог .vite-temp vite не принадлежит bi — uid 10001 получит EACCES")
        self.assertNotRegex(builder, r"chown -R [^\n]*/platform/node_modules\b",
                            "зависимости образа не должны принадлежать сборке решения")

    def test_caddy_healthcheck_probes_both_published_ports(self):
        """Ревью круга 3, п.2: комментарий обещал готовность двух портов, проверялся один."""
        test = COMPOSE["services"]["caddy"]["healthcheck"]["test"]
        self.assertEqual(test[0], "CMD-SHELL")
        cmd = test[1]
        for port, path in (("8080", "/airflow/health"), ("8081", "/airflow/health")):
            self.assertIn(f"http://127.0.0.1:{port}{path}", cmd, f"порт {port} не проверяется")
        self.assertIn("&&", cmd, "оба порта обязаны пройти (И), иначе частично сломанный прокси — healthy")

    def test_reset_raw_passes_loader_password_via_env_file_only_not_host_argv(self):
        """Ревью п.3: раньше в argv уходил DSN с literal ${CLICKHOUSE_LOADER_PASSWORD} (shell не раскрывает
        рекурсивно), а пароль попадал в argv python внутри контейнера. Теперь: контейнеру — только пароль
        lab_loader через --env-file с одной строкой, DSN собирает entrypoint образа внутри; в argv нет
        ни DSN, ни пароля, ни bash -c с переменными."""
        self._make_state()
        self._fake_ps_healthy()
        r = self.run_lab("reset-raw", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.argv_calls()
        run = [c for c in calls if c and c[0] == "run"]
        self.assertEqual(len(run), 1, calls)
        self.assertEqual(run[0][-1], "neral-lab/loader:1", "после образа не должно быть аргументов/bash -c")
        flat = "\0".join(run[0])
        for secret in ("s3cret-loader", "s3cret-candidate", "pw-postgres-s3cret", "ap-s3cret", "JDJh"):
            self.assertNotIn(secret, flat, "секрет в argv хоста")
        self.assertNotIn("${CLICKHOUSE_LOADER_PASSWORD}", flat, "нераскрывшийся DSN в argv")
        self.assertNotIn("DSN=", flat, "DSN в argv контейнера")
        # --env-file указывает на /dev/fd (process substitution) — файл с одной строкой, только пароль загрузчика
        self.assertTrue(any(a.startswith("/dev/fd/") for a in run[0][run[0].index("--env-file") + 1:run[0].index("--env-file") + 2]), run[0])
        self.assertIn("CLICKHOUSE_USER=lab_loader", run[0])
        self.assertIn("CLICKHOUSE_HOST=clickhouse", run[0])
        self.assertNotIn("pip install", flat, "установка пакетов в рантайме запрещена")
        self.assertIn("/dataset:ro", flat)

    def test_reset_raw_failure_prints_no_traceback_and_masks_password(self):
        """Отказ загрузчика: вывод без traceback (в нём может быть DSN), пароль замаскирован, код 1."""
        self._make_state()
        fake = self.bindir / "docker"
        traceback = ("Traceback (most recent call last):\n  File \"/app/loader_entry.py\", line 30, in <module>\n"
                     "clickhouse_driver.errors.NetworkError: Code: 81.\nHost: clickhouse:9000\n"
                     "DSN: clickhouse://lab_loader:s3cret-loader@clickhouse:9000/retail\n")
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ "$1" == run ]] && { printf %s "$FAKE_OUT"; exit 1; }; '
                                             '[[ "$1" == compose && " ${*} " == *" ps "* ]] && printf healthy; exit 0'))
        self.env["FAKE_OUT"] = traceback
        r = self.run_lab("reset-raw", "--yes")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("s3cret-loader", r.stdout + r.stderr, "пароль в выводе при отказе")
        self.assertNotIn("s3cret-loader", (self.state / "lab.log").read_text(), "пароль в журнале")
        self.assertIn("DSN: clickhouse://lab_loader:***@clickhouse", r.stdout)
        self.assertIn("не удалась", r.stderr)
        out = self.state / "reset-raw.out"  # сырой вывод — 0600 по umask, вне git
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

    def test_dbt_runs_under_compose_run(self):
        self._make_state()
        for argv, expect in ((["dbt", "--", "debug"], ["dbt", "debug"]), (["dbt", "debug"], ["dbt", "debug"])):
            with self.subTest(argv=argv):
                self.log.unlink(missing_ok=True)
                r = self.run_lab(*argv)
                self.assertEqual(r.returncode, 0, r.stderr)
                calls = self.argv_calls()
                self.assertTrue(any(c[0] == "compose" and "run" in c and c[-2:] == expect for c in calls), calls)
        r = self.run_lab("dbt")
        self.assertEqual(r.returncode, 1, "dbt без аргументов должен отказать, а не запускать dbt без команды")

    def test_compose_gets_both_env_files_as_interpolation(self):
        """Ревью п.2: --env-file задаёт интерполяцию, а не путь service env_file; lab.sh передаёт оба файла
        из LAB_STATE (compose их не найдёт сам — они вне project directory)."""
        self._make_state()
        self.run_lab("dbt", "debug")
        c = [c for c in self.argv_calls() if c and c[0] == "compose"][0]
        env_files = [c[i + 1] for i, a in enumerate(c) if a == "--env-file"]
        self.assertEqual(env_files, [str(self.state / "base.env"), str(self.state / "secret.env")])
        self.assertIn("--project-directory", c)
        self.assertNotIn("env_file", " ".join(c))

    def test_local_compose_project_is_passed_to_compose_and_used_for_network(self):
        """Локальный прогон рядом с чужими стеками: LAB_COMPOSE_PROJECT задаёт -p compose и имя
        сети для одноразовых контейнеров (${PROJECT}_default). Без override — прежний neral-lab."""
        self._make_state()
        self._fake_ps_healthy()
        self.env["LAB_COMPOSE_PROJECT"] = "neral-lab-local-test"
        r = self.run_lab("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        compose_call = [c for c in self.argv_calls() if c and c[0] == "compose"][0]
        self.assertIn("-p", compose_call)
        self.assertEqual(compose_call[compose_call.index("-p") + 1], "neral-lab-local-test")
        self.log.unlink()
        r = self.run_lab("sql", "SELECT 1")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = [c for c in self.argv_calls() if c and c[0] == "run"][0]
        self.assertIn("neral-lab-local-test_default", run)

    def test_local_compose_project_must_be_normalized_before_docker(self):
        """compose нормализует имя project; несовпадение с ${PROJECT}_default ломает сеть sql/reset-raw —
        отказ до Docker, а не непонятная ошибка сети."""
        self._make_state()
        self.env["LAB_COMPOSE_PROJECT"] = "Neral-Lab-Local"
        r = self.run_lab("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("LAB_COMPOSE_PROJECT", r.stderr)
        self.assertEqual(self.argv_calls(), [])

    def test_init_state_files_and_secrets_not_printed(self):
        # fake docker отвечает на hash-password bcrypt-хешем с '$' (реальный формат caddy); читает stdin
        fake = self.bindir / "docker"
        bcrypt = "$2y$05$aBcDeFgHiJkLmNoPqRsTuKeXvWz1Yz2X3Y4Z5W6a7b8c9d0e1f"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
        self.env["FAKE_BCRYPT"] = bcrypt
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 0, r.stderr)
        secret = (self.state / "secret.env").read_text()
        base = (self.state / "base.env").read_text()
        # umask 077 до создания любых файлов state
        for f in ("base.env", "secret.env", "page-password", "lab.log"):
            self.assertEqual(stat.S_IMODE((self.state / f).stat().st_mode), 0o600, f)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in self.state.iterdir() if p.name.endswith(".tmp")], [], "временные файлы не переименованы")
        # base.env — только образы; секретов в нём нет
        self.assertNotIn("PASSWORD", base)
        self.assertIn("CLICKHOUSE_IMAGE=", base)
        # bcrypt-хеш хранится в single quotes, literal: compose --env-file интерполирует '$' только в
        # unquoted/double-quoted значениях (ревью круга 2, п.2)
        self.assertIn(f"LAB_BASIC_AUTH_HASH='{bcrypt}'\n", secret)
        for l in secret.splitlines():
            if l and not l.startswith("#"):
                k, v = l.split("=", 1)
                self.assertRegex(k, r"^[A-Z_]+$", l)
                if k in ("AIRFLOW_USERNAME", "LAB_BASIC_AUTH_USER", "AIRFLOW_ROLE"):
                    self.assertNotIn("'", v, f"{k}: не секрет, без кавычек")
                    continue
                self.assertRegex(v, r"^'[^']*'$", f"{k}: значение не в single quotes")
                self.assertNotIn("${", v[1:-1], f"{k}: значение похоже на подстановку")
        self.assertIn("AIRFLOW_ROLE=User", secret)
        secrets = [l.split("=", 1)[1][1:-1] for l in secret.splitlines()
                   if l and not l.startswith("#") and "=" in l
                   and l.split("=")[0] not in ("AIRFLOW_USERNAME", "LAB_BASIC_AUTH_USER", "AIRFLOW_ROLE", "LAB_BASIC_AUTH_HASH")]
        self.assertTrue(all(len(x) >= 16 for x in secrets), "короткие секреты")
        for s in secrets:
            self.assertNotIn(s, r.stdout + r.stderr, "секрет напечатан")
            self.assertNotIn(s, self.log.read_text(), "секрет в argv docker")
        self.assertNotIn(bcrypt, r.stdout + r.stderr, "bcrypt-хеш напечатан")
        self.assertNotIn(bcrypt, self.log.read_text(), "bcrypt-хеш в argv docker")
        self.assertTrue((self.state / "dataset" / "manifest.json").exists())
        import json
        self.assertEqual(json.loads((self.state / "dataset" / "manifest.json").read_text())["seed"], 42)
        # повторный init не перегенерирует секреты
        r2 = self.run_lab("init")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual((self.state / "secret.env").read_text(), secret)

    def test_init_creates_empty_assignment_page_directory(self):
        """#37 блок 2a: init создаёт каталог страницы, который compose монтирует в Caddy (:ro). Самой страницы
        до render-page нет — корень отвечает 404, и это явное состояние, а не заглушка."""
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
        self.env["FAKE_BCRYPT"] = "$2y$05$aBcDeFgHiJkLmNoPqRsTuKeXvWz1Yz2X3Y4Z5W6a7b8c9d0e1f"
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        page = self.state / "page"
        self.assertTrue(page.is_dir(), "init не создал каталог страницы для монтирования")
        self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o700)
        self.assertEqual(list(page.iterdir()), [], "init не рисует страницу заранее")

    def test_render_page_writes_page_from_state_without_platform_secrets(self):
        """Страница задания собирается командой runtime из синтетического state: реквизиты кандидата есть,
        паролей загрузчика/Postgres/ключей Airflow и пароля самой страницы — нет; docker не вызывается."""
        import json

        self._make_state()
        (self.state / "page").mkdir()
        (self.state / "page-password").write_text("page-pw-synthetic\n")
        (self.state / "page-password").chmod(0o600)
        task = self.tmp / "README.md"
        task.write_text("# Задание\n\nБизнес-запрос заказчика.\n", encoding="utf-8")
        gitea = self.tmp / "gitea"
        gitea.mkdir()
        (gitea / "larch-01.json").write_text(json.dumps({
            "assignment": "larch-01", "user": "cand-larch-01", "password": "gw-synthetic",
            "phase": "ready", "template": {}}), encoding="utf-8")
        (gitea / "larch-01.json").chmod(0o600)
        # без обязательных аргументов — явный отказ, не пишется ничего
        r = self.run_lab("render-page", "--task", str(task))
        self.assertEqual(r.returncode, 1)
        self.assertIn("нужны --task", r.stderr)
        r = self.run_lab("render-page", "--task", str(task), "--gitea-state", str(gitea / "larch-01.json"),
                         "--gitea-url", "https://gitea.example.test")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        page = (self.state / "page" / "index.html").read_text(encoding="utf-8")
        for value in ("s3cret-candidate", "ap-s3cret", "cand-larch-01", "gw-synthetic", "larch_valley"):
            self.assertIn(value, page, "реквизит кандидата не попал на страницу")
        for secret in ("s3cret-loader", "pw-postgres-s3cret", "fk-s3cret", "JDJh$12$h8xYz",
                       "page-pw-synthetic"):
            self.assertNotIn(secret, page, "платформенный секрет на странице кандидата")
            self.assertNotIn(secret, r.stdout + r.stderr, "секрет напечатан")
        self.assertEqual(stat.S_IMODE((self.state / "page" / "index.html").stat().st_mode), 0o600)
        credentials = self.state / "page" / "candidate-credentials.json"
        artifact = json.loads(credentials.read_text())
        self.assertEqual(set(artifact), {"CLICKHOUSE_CANDIDATE_PASSWORD", "AIRFLOW_USERNAME",
                                       "AIRFLOW_PASSWORD", "GITEA_USERNAME", "GITEA_PASSWORD",
                                       "GITEA_REPOSITORY_URL"})
        self.assertEqual(artifact["GITEA_PASSWORD"], "gw-synthetic")
        self.assertEqual(stat.S_IMODE(credentials.stat().st_mode), 0o600)
        for secret in ("s3cret-loader", "pw-postgres-s3cret", "fk-s3cret", "page-pw-synthetic"):
            self.assertNotIn(secret, credentials.read_text())
        self.assertEqual(self.argv_calls(), [], "рендерер страницы не должен вызывать docker")

    def test_init_dataset_is_readable_by_loader_uid_without_publishing_state(self):
        """Живой прогон run5 (05f6e22): `reset-raw --yes` падал на `PermissionError: /dataset/manifest.json` —
        набор создавался под umask 077 (каталог 0700, файлы 0600), а загрузчик в контейнере работает
        от ДРУГОГО непривилегированного uid (`USER loader` в Dockerfile.loader), поэтому не мог даже
        пройти в смонтированный `/dataset`. Контракт: каталоги набора 0755, файлы 0644 (нужны обход
        `/dataset` и чтение manifest/CSV), а state (0700), base.env/secret.env/page-password (0600) —
        по-прежнему закрыты: bind монтирует только dataset, секреты не публикуются."""
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
        self.env["FAKE_BCRYPT"] = "$2y$05$aBcDeFgHiJkLmNoPqRsTuKeXvWz1Yz2X3Y4Z5W6a7b8c9d0e1f"
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dataset = self.state / "dataset"
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700, "родитель state опубликован")
        for f in ("base.env", "secret.env", "page-password"):
            self.assertEqual(stat.S_IMODE((self.state / f).stat().st_mode), 0o600, f)
        self.assertEqual(stat.S_IMODE(dataset.stat().st_mode), 0o755, "загрузчик не пройдёт в /dataset")
        # для чтения другим uid нужны биты other (реальное чтение чужим uid — живой блок на ВМ)
        self.assertTrue(stat.S_IMODE(dataset.stat().st_mode) & stat.S_IROTH, dataset)
        self.assertTrue(stat.S_IMODE(dataset.stat().st_mode) & stat.S_IXOTH, dataset)
        names = sorted(p.name for p in dataset.iterdir())
        self.assertIn("manifest.json", names)
        self.assertTrue(all(n == "manifest.json" or n.endswith(".csv") for n in names), names)
        for p in dataset.rglob("*"):
            want = 0o755 if p.is_dir() else 0o644
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), want, str(p))
            self.assertTrue(stat.S_IMODE(p.stat().st_mode) & stat.S_IROTH, f"файл не читается другим uid: {p}")

    def test_reset_raw_fixes_dataset_modes_of_existing_state_without_touching_secrets(self):
        """Существующий state (созданный до исправления) несёт набор 0700/0600 — `reset-raw` чинит права
        перед загрузкой, генератор при этом не перезапускается. Нормализация ограничена каталогом набора:
        симлинк внутри dataset не разворачивается (цель остаётся 0600), state/secret.env не меняются,
        `chmod -R` по state нет."""
        self._make_state()
        self._fake_ps_healthy()
        self.state.chmod(0o700)  # как после init
        dataset = self.state / "dataset"
        (dataset / "raw_customer.csv").write_text("id,name\n1,a\n")
        (dataset / "sub").mkdir()
        (dataset / "sub" / "extra.csv").write_text("x\n1\n")
        os.symlink(self.state / "secret.env", dataset / "secret-link")
        dataset.chmod(0o700)
        (dataset / "sub").chmod(0o700)
        for p in (dataset / "manifest.json", dataset / "raw_customer.csv", dataset / "sub" / "extra.csv"):
            p.chmod(0o600)
        before = (self.state / "secret.env").read_text()
        r = self.run_lab("reset-raw", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(stat.S_IMODE(dataset.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((dataset / "sub").stat().st_mode), 0o755)
        for p in (dataset / "manifest.json", dataset / "raw_customer.csv", dataset / "sub" / "extra.csv"):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644, str(p))
        # нормализация не пошла по симлинку и не вышла за dataset
        self.assertEqual(stat.S_IMODE((self.state / "secret.env").stat().st_mode), 0o600,
                         "chmod по симлинку/выход за dataset")
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual((self.state / "secret.env").read_text(), before)
        self.assertEqual((dataset / "manifest.json").read_text(), "{}", "набор перегенерирован")
        body = LAB_SH.read_text().split("normalize_dataset_modes() {", 1)[1].split("\n}", 1)[0]
        self.assertNotIn("-R", body, "рекурсивный chmod по state недопустим")
        self.assertIn('"$DATASET_DIR"', body, "нормализация должна быть ограничена каталогом набора")

    def test_init_recovers_from_partial_state(self):
        """Частичный сбой прошлого init (остался только base.env или только secret.env): повторный init
        пересоздаёт оба файла, а не считает state готовым с одним файлом."""
        for leftover in ("base.env", "secret.env"):
            with self.subTest(leftover=leftover):
                shutil.rmtree(self.state, ignore_errors=True)
                self.state.mkdir()
                (self.state / leftover).write_text("STALE=1\n")
                fake = self.bindir / "docker"
                fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
                self.env["FAKE_BCRYPT"] = "$2y$05$abcdefghijklmnopqrstuv"
                r = self.run_lab("init")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("STALE", (self.state / leftover).read_text(), "старый файл не пересоздан")

    def test_refuses_when_state_partial(self):
        self.state.mkdir()
        (self.state / "base.env").write_text("CLICKHOUSE_IMAGE=x:1\n")
        r = self.run_lab("start")
        self.assertEqual(r.returncode, 1)
        self.assertIn("lab.sh init", r.stderr)
        self.assertEqual(self.argv_calls(), [])

    def test_mask_replaces_real_secret_values_in_output(self):
        """Отрицательная проверка на фактическом выводе: mask() подставляет реальные значения из secret.env
        (включая '$' в bcrypt и спецсимволы), а не ищет строки по именам переменных."""
        self._make_state()
        fake = self.bindir / "docker"
        line = ("Container neral-lab-x-1 started: dsn=clickhouse://lab_loader:s3cret-loader@clickhouse "
                "hash=JDJh$12$h8xYz pg=pw-postgres-s3cret\n")
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" up "* ]] && printf %s "$FAKE_OUT"; exit 0'))
        self.env["FAKE_OUT"] = line
        r = self.run_lab("start")
        self.assertEqual(r.returncode, 0, r.stderr)
        for secret in ("s3cret-loader", "JDJh$12$h8xYz", "pw-postgres-s3cret"):
            self.assertNotIn(secret, r.stdout, "секрет в stdout")
            self.assertNotIn(secret, (self.state / "lab.log").read_text(), "секрет в журнале")
        self.assertIn("dsn=clickhouse://lab_loader:***@clickhouse hash=*** pg=***", r.stdout)
        self.assertEqual(stat.S_IMODE((self.state / "lab.log").stat().st_mode), 0o600)

    def test_dotenv_single_quotes_keep_bcrypt_dollar_name_literal(self):
        """Ревью круга 2, п.2: dotenv Compose интерполирует $VAR в unquoted/double-quoted значениях — bcrypt
        с '$2a$12$POSTGRES_PASSWORD...' был бы искажён. secret.env парсим по правилам dotenv (unquoted и
        double-quoted раскрывают $имя/${имя}, single-quoted — literal) и сверяем с исходным хешем; хеш
        содержит имя реальной переменной того же файла — самый опасный случай. Значение секрета в выводе
        теста не печатается (сравнение через assertEqual без подстановки в сообщение)."""
        bcrypt = "$2a$12$POSTGRES_PASSWORD$abcdefghijklmnopqrstuv"
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace("exit 0", '[[ " ${*} " == *" hash-password "* ]] && cat >/dev/null && printf %s "$FAKE_BCRYPT"; exit 0'))
        self.env["FAKE_BCRYPT"] = bcrypt
        r = self.run_lab("init")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (self.state / "secret.env").read_text()
        self.assertIn(f"LAB_BASIC_AUTH_HASH='{bcrypt}'\n", text)
        values = {}
        for l in text.splitlines():
            if not l or l.startswith("#") or "=" not in l:
                continue
            k, v = l.split("=", 1)
            if len(v) >= 2 and v[0] == v[-1] == "'":
                values[k] = v[1:-1]  # literal
            else:
                values[k] = re.sub(r"\$\{?([A-Z_]+)\}?", lambda m: values.get(m.group(1), ""), v.strip('"'))
        self.assertTrue(values["LAB_BASIC_AUTH_HASH"] == bcrypt, "dotenv исказил bcrypt с $именем")
        self.assertNotIn(bcrypt, r.stdout + r.stderr)
        # reset-raw: `docker run --env-file` (не compose) не понимает кавычек — в его env-файл должно
        # уйти значение без кавычек; argv хоста — без пароля
        self._fake_ps_healthy()
        self.log.unlink(missing_ok=True)
        r = self.run_lab("reset-raw", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = [c for c in self.argv_calls() if c and c[0] == "run"][0]
        self.assertTrue(run[run.index("--env-file") + 1].startswith("/dev/fd/"))
        flat = "\0".join(run)
        self.assertNotIn(values["CLICKHOUSE_LOADER_PASSWORD"], flat)

    def test_health_waits_for_bi(self):
        """BI входит в HEALTH_SERVICES: сломанный BI — runtime не готов (код 1)."""
        self._make_state()
        sleepdir = self.tmp / "sleepbin"
        sleepdir.mkdir()
        (sleepdir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
        (sleepdir / "sleep").chmod(0o755)
        self.env["PATH"] = f"{sleepdir}:{self.env['PATH']}"
        fake = self.bindir / "docker"
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && { case " ${*} " in *" bi "*) printf unhealthy;; *) printf healthy;; esac; }; exit 0'))
        r = self.run_lab("health")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("не готово", r.stdout)
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && printf healthy; exit 0'))
        r = self.run_lab("health")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("bi", r.stdout.split("healthy: ")[1].split())

    def test_health_waits_for_scheduler_and_caddy(self):
        """Ревью круга 2, п.4: health должен ждать scheduler и caddy, а не объявлять готовность при
        сломанном scheduler. Пауза между проверками подменяется через PATH, чтобы не ждать 5 минут."""
        self._make_state()
        sleepdir = self.tmp / "sleepbin"
        sleepdir.mkdir()
        (sleepdir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
        (sleepdir / "sleep").chmod(0o755)
        self.env["PATH"] = f"{sleepdir}:{self.env['PATH']}"
        fake = self.bindir / "docker"
        # healthy всё, кроме scheduler — health обязан выйти с кодом 1 и назвать сервисы
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && { case " ${*} " in *airflow-scheduler*) printf starting;; *) printf healthy;; esac; }; exit 0'))
        r = self.run_lab("health")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("не готово", r.stdout)
        self.assertNotIn("healthy: ", r.stdout)
        # теперь все healthy
        fake.write_text(FAKE_DOCKER.replace(
            "exit 0", '[[ "$1" == compose && " ${*} " == *" ps "* ]] && printf healthy; exit 0'))
        r = self.run_lab("health")
        self.assertEqual(r.returncode, 0, r.stdout)
        for s in ("airflow-scheduler", "caddy"):
            self.assertIn(s, r.stdout)

    def _make_state(self):
        self.state.mkdir()
        (self.state / "base.env").write_text("CLICKHOUSE_IMAGE=x:1\n")

        def q(v):  # значения secret.env — в single quotes (dotenv literal), как пишет lab.sh init
            return f"'{v}'"

        (self.state / "secret.env").write_text(
            f"POSTGRES_PASSWORD={q('pw-postgres-s3cret')}\nAIRFLOW_FERNET_KEY={q('fk-s3cret')}\n"
            f"AIRFLOW_WEBSERVER_SECRET_KEY={q('sk-s3cret')}\nAIRFLOW_USERNAME=u\nAIRFLOW_PASSWORD={q('ap-s3cret')}\n"
            f"AIRFLOW_ROLE=User\nCLICKHOUSE_CANDIDATE_PASSWORD={q('s3cret-candidate')}\n"
            f"CLICKHOUSE_LOADER_PASSWORD={q('s3cret-loader')}\nLAB_BASIC_AUTH_USER=candidate\n"
            f"LAB_BASIC_AUTH_HASH={q('JDJh$12$h8xYz')}\n")
        (self.state / "secret.env").chmod(0o600)
        (self.state / "dataset").mkdir()
        (self.state / "dataset" / "manifest.json").write_text("{}")


class BiImageTest(unittest.TestCase):
    """Платформенный образ BI (bi/Dockerfile): непривилегированный пользователь, фиксированные зависимости,
    установки только при сборке образа; frontend собран с base /bi/ (префикс Caddy), без карт/PostgreSQL/demo."""

    BI = HERE / "bi"

    def test_dockerfile_non_root_pinned_no_runtime_installs(self):
        df = (self.BI / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER bi", df, "образ BI не переключается на непривилегированного пользователя")
        self.assertIn("useradd", df)
        self.assertLess(df.index("USER bi"), df.rindex("CMD"), "CMD после USER bi — процесс не от root")
        self.assertIn("npm ci", df, "frontend ставится ровно по lockfile (npm ci), не npm install")
        self.assertNotIn("npm install", df)
        self.assertIn("pip install --no-cache-dir -r requirements.txt", df)
        self.assertRegex(df, r"(?m)^FROM node:22-alpine", "frontend stage не закреплён")
        self.assertRegex(df, r"(?m)^FROM python:3\.12-slim", "runtime stage не закреплён")
        self.assertIn("/healthz", df, "HEALTHCHECK образа не по /healthz")
        self.assertNotIn("dbt deps", df)
        # требований — только FastAPI/uvicorn фиксированных версий; никаких драйверов БД (stdlib urllib)
        req = (self.BI / "requirements.txt").read_text(encoding="utf-8").split()
        self.assertEqual(req, ["fastapi==0.118.0", "uvicorn==0.37.0"])

    def test_lockfile_is_copy_of_demo_with_integrity(self):
        """Lockfile — копия demo/web/frontend/package-lock.json (v3): выдумывать integrity нельзя. Все
        пакеты имеют integrity; зависимости package.json совпадают с lock (иначе npm ci падает)."""
        lock = json.loads((self.BI / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["lockfileVersion"], 3)
        self.assertTrue(all(v.get("integrity") for k, v in lock["packages"].items() if k), "пакет без integrity")
        pkg = json.loads((self.BI / "frontend" / "package.json").read_text(encoding="utf-8"))
        root = lock["packages"][""]
        for section in ("dependencies", "devDependencies"):
            self.assertEqual(pkg[section], root.get(section), f"{section}: package.json и lock расходятся")
            for name, ver in pkg[section].items():
                self.assertEqual(lock["packages"][f"node_modules/{name}"]["version"], ver, name)
        demo = HERE.parents[1] / "demo" / "web" / "frontend" / "package-lock.json"
        if demo.exists():
            demo_lock = json.loads(demo.read_text(encoding="utf-8"))
            self.assertEqual({k: v.get("integrity") for k, v in lock["packages"].items() if k},
                             {k: v.get("integrity") for k, v in demo_lock["packages"].items() if k},
                             "integrity в lock BI отличается от demo (не скопирован, а изменён)")

    def test_frontend_neutral_example_only(self):
        src = "".join(p.read_text(encoding="utf-8") for p in (self.BI / "frontend" / "src").glob("*.tsx"))
        for banned in ("maplibre", "supercluster", "romi", "aurevia", "Ауревия", "postgres", "revenue"):
            self.assertIsNone(re.search(rf"(?i)\b{banned}\b", src), f"frontend BI содержит {banned!r}")
        self.assertIn("/bi/api/ping", src, "frontend должен ходить в API тем же префиксом /bi")
        self.assertIn('base: "/bi/"', (self.BI / "frontend" / "vite.config.ts").read_text(encoding="utf-8"))
        self.assertFalse((self.BI / "frontend" / "node_modules").exists(), "node_modules вне git")
        self.assertFalse((self.BI / "frontend" / "dist").exists(), "dist вне git")
        api = (self.BI / "api" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("psycopg", api, "BI подключается к ClickHouse, не к PostgreSQL")
        self.assertIn("SELECT 1", api)
        self.assertNotRegex(api, r"(?i)romi|revenue|orders\b.*sum", "API содержит предметный расчёт")

    def test_dockerfile_copy_sources_resolve_against_lab_build_context(self):
        """Контекст сборки — lab/ (recipes/lab.sh build: `docker build -f runtime/bi/Dockerfile .` из lab/,
        как и у остальных платформенных образов). Каждый COPY-источник Dockerfile должен существовать
        относительно lab/ — иначе сборка падает до любого RUN (дефект круга 1: пути были `bi/...`).
        Разбираем инструкции реально (продолжение строк через \\), а не ищем одну строку."""
        lab = HERE.parent
        # HERE = lab/runtime → корень репозитория parents[1]; рецепт может отсутствовать в другом дереве (e2e-ветка)
        recipe_path = HERE.parents[1] / "e2e" / "stand" / "a2" / "recipes" / "lab.sh"
        self.assertTrue(recipe_path.exists(), f"нет {recipe_path}: рецепт стенда обязателен для согласования контекста")
        recipe = recipe_path.read_text(encoding="utf-8")
        # рецепт и Dockerfile согласованы: контекст в рецепте — тот же каталог, относительно которого
        # записаны COPY-источники (lab/, «.» после -f runtime/bi/Dockerfile)
        m = re.search(r'docker build[^\n]*-f runtime/bi/Dockerfile (?P<ctx>\S+)', recipe)
        self.assertIsNotNone(m, "в рецепте стенда нет docker build для runtime/bi/Dockerfile")
        self.assertEqual(m.group("ctx"), ".", "контекст сборки BI в рецепте должен быть lab/ ('.')")
        df = (self.BI / "Dockerfile").read_text(encoding="utf-8")
        logical = []
        for line in df.splitlines():
            s = line.strip()
            if s.startswith("#"):
                continue
            if logical and logical[-1].endswith("\\"):
                logical[-1] = logical[-1][:-1] + " " + s
            else:
                logical.append(s)
        copies = [l for l in logical if l and l.split()[0].upper() == "COPY"]
        self.assertGreaterEqual(len(copies), 4, "в Dockerfile ожидается ≥4 COPY")
        resolved = []
        for c in copies:
            parts = [p for p in c.split()[1:] if not p.startswith("--")]
            srcs, dest = parts[:-1], parts[-1]
            if "--from=" in c:
                self.assertTrue(srcs[0].startswith("/"), f"COPY --from: {srcs[0]} должен быть абсолютным в stage")
                continue
            for src in srcs:
                p = lab / src.rstrip("/")
                self.assertTrue(p.exists(), f"COPY-источник {src!r} не существует относительно контекста lab/")
                resolved.append(src)
        self.assertTrue(all(s.startswith("runtime/bi/") for s in resolved), resolved)
        self.assertIn("runtime/bi/api/", resolved, "исходники API не копируются в образ")
        self.assertIn("runtime/bi/frontend/src/", resolved, "исходники frontend (src) не копируются в образ")
        self.assertIn("runtime/bi/frontend/index.html", resolved, "index.html frontend не копируется в образ")
        self.assertIn("runtime/bi/build/", resolved, "платформенный конфиг сборки не копируется в builder")
        self.assertIn("runtime/bi/build.sh", resolved, "платформенный build.sh не копируется в builder")
        self.assertIn("runtime/bi/requirements.txt", resolved)
        self.assertNotIn("runtime/bi/frontend/", resolved, "каталог frontend целиком (vite.config, tsconfig) в образ не копируется")

    def test_dockerfile_two_targets_builder_nonroot_fixed_uid(self):
        """Два target: builder (node + node_modules, ENTRYPOINT — платформенный build.sh: tsc + vite build,
        без npm) и runtime (python, uvicorn api.main:app). Оба заканчиваются на USER bi; uid фиксирован
        (10001) — с ним согласован --user в lab.sh bi-deploy. Нейтральный пример собирается тем же build.sh."""
        df = (self.BI / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM node:22-alpine AS builder", df)
        self.assertIn("FROM python:3.12-slim AS runtime", df)
        builder, runtime = df.split("FROM python:3.12-slim AS runtime")
        self.assertRegex(builder, r"(?m)^USER bi$", "builder не переключается на bi")
        self.assertRegex(runtime, r"(?m)^USER bi$", "runtime не переключается на bi")
        self.assertLess(builder.rindex("USER bi"), builder.rindex("ENTRYPOINT"), "ENTRYPOINT после USER bi")
        self.assertNotRegex(builder.split("USER bi")[-1], r"(?m)^RUN ", "в builder есть RUN после USER bi (сборка уходит под bi)")
        self.assertIn("adduser -u 10001", builder, "uid пользователя bi в builder не фиксирован")
        self.assertIn("groupadd --gid 10001", runtime, "gid пользователя bi в runtime не фиксирован")
        self.assertIn('ENTRYPOINT ["/platform/build.sh", "/work/src-ro", "/out"]', builder)
        # devDeps (tsc, vite, @vitejs/plugin-react) — devDependencies: NODE_ENV=production до npm ci их бы исключил
        self.assertNotRegex(builder, r"(?m)^ENV NODE_ENV=production", "NODE_ENV=production до npm ci исключает devDeps")
        self.assertLess(builder.index("npm ci"), builder.index("USER bi"), "npm ci должен идти до USER bi")
        # нейтральный пример собирается тем же build.sh от root до USER bi; конфиги лежат в /platform/build/ —
        # те же пути, что использует build.sh (дефект круга 1: tsconfig искали в /platform/)
        self.assertIn("COPY runtime/bi/build/ /platform/build/", builder)
        self.assertIn("/platform/build.sh /work/src-ro /out", builder)
        self.assertLess(builder.rindex("USER bi"), builder.rindex("ENTRYPOINT"), "ENTRYPOINT после USER bi")
        self.assertIn("COPY --from=builder --chown=bi:bi /out/ /app/static/", df, "нейтральный пример не берётся из builder")
        self.assertIn("rm -rf /work/src-ro /work/src /work/public /work/index.html /work/tsconfig.json /work/node_modules", builder,
                      "рабочий каталог /work не очищается после сборки примера (там работает build.sh решения)")
        build_sh = (self.BI / "build.sh").read_text(encoding="utf-8")
        self.assertFalse([l for l in build_sh.splitlines() if l.strip() and not l.strip().startswith("#") and re.search(r'(^|[\s;"\'])npm\b', l)],
                         "build.sh запускает npm (lifecycle-скрипты решения)")
        self.assertIn('"$NODE/tsc" --noEmit -p /work/tsconfig.json', build_sh)
        self.assertIn("cp /platform/build/tsconfig.json /work/tsconfig.json", build_sh)
        self.assertIn('"$NODE/vite" build --config /platform/build/vite.config.mjs', build_sh)
        # include: ["src"] — относительно каталога tsconfig; build.sh кладёт копию конфига в /work → /work/src
        # (cwd=/work роли не играет: -p /platform/build/tsconfig.json смотрел бы в /platform/build/src — пусто)
        ts = json.loads((self.BI / "build" / "tsconfig.json").read_text(encoding="utf-8"))
        self.assertEqual(ts["include"], ["src"], "include должен быть относительным (каталог tsconfig = /work при деплое)")
        self.assertNotIn("/work/src", json.dumps(ts), "абсолютные пути в tsconfig привязали бы его к одному каталогу")
        recipe = (HERE.parents[1] / "e2e" / "stand" / "a2" / "recipes" / "lab.sh").read_text(encoding="utf-8")
        self.assertRegex(recipe, r"--target builder -f runtime/bi/Dockerfile \.", "рецепт не собирает target builder")
        self.assertRegex(recipe, r"--target runtime -f runtime/bi/Dockerfile \.", "рецепт не собирает target runtime")
        self.assertRegex((HERE / ".env.example").read_text(encoding="utf-8"), r"(?m)^BI_BUILDER_IMAGE=neral-lab/bi-builder:1$")

    def test_solution_api_loader_contract(self):
        """Платформенный загрузчик: нет /solution/api/main.py → нейтральный пример; есть — импортируется модуль
        solution_main и обслуживается его app (+ /healthz, если роута нет); решение, упавшее на импорте, НЕ
        подменяется нейтральной страницей — /healthz 503 с типом ошибки (без текста), контейнер unhealthy."""
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        stubs = self.tmp / "stubs" / "fastapi"
        stubs.mkdir(parents=True)
        (stubs / "__init__.py").write_text(
            "class FastAPI:\n"
            "    def __init__(self, **kw): self.routes = {}; self.title = kw.get('title', '')\n"
            "    def get(self, *a, **k):\n"
            "        def deco(f): self.routes[a] = f; return f\n"
            "        return deco\n"
            "    def add_api_route(self, path, f, **k): self.routes[(path,)] = f\n"
            "    def mount(self, *a, **k): pass\n")
        (stubs / "responses.py").write_text(
            "def JSONResponse(body, status_code=None): return (body, status_code)\n"
            "class FileResponse:\n    def __init__(self, *a, **k): pass\n")
        (stubs / "staticfiles.py").write_text("class StaticFiles:\n    def __init__(self, **k): pass\n")
        runner = self.tmp / "run_loader.py"
        runner.write_text(
            "import json, runpy, sys\n"
            "sys.path.insert(0, " + repr(str(stubs.parent)) + ")\n"
            "ns = runpy.run_path(" + repr(str(HERE / "bi" / "api" / "main.py")) + ", run_name='bi_main')\n"
            "app = ns['app']\n"
            "out = {'title': app.title, 'routes': sorted(str(a) for a in app.routes),\n"
            "       'solution_present': ns['SOLUTION'].joinpath('api', 'main.py').is_file()}\n"
            "for key in ('/healthz', '/api/solution'):\n"
            "    f = app.routes.get((key,))\n"
            "    if f: out[key] = f()\n"
            "out['routes'] = [r.strip(\"()',\") for r in out['routes']]\n"
            "print(json.dumps(out, default=str))\n")
        sol = self.tmp / "solution"

        def run():
            env = {"HOME": str(self.tmp), "BI_SOLUTION_DIR": str(sol), "BI_STATIC_DIR": str(sol / "static"),
                   "BI_FALLBACK_STATIC_DIR": str(self.tmp / "none")}
            r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        # нет решения → нейтральный пример: /api/ping и /healthz
        out = run()
        self.assertIn("/api/ping", out["routes"])
        self.assertIn("/healthz", out["routes"])
        self.assertFalse(out["solution_present"])
        self.assertEqual(out["/healthz"], {"ok": True})
        # решение без /healthz → платформа добавляет свой; роуты решения на месте, нейтральный пример не просачивается
        (sol / "api").mkdir(parents=True)
        (sol / "api" / "main.py").write_text(
            "from fastapi import FastAPI\n"
            "from fastapi.responses import JSONResponse\n"
            "import helper\n"
            "app = FastAPI(title='solution')\n"
            "@app.get('/api/solution')\n"
            "def solution(): return JSONResponse({'v': helper.V})\n")
        (sol / "api" / "helper.py").write_text("V = 7\n")
        out = run()
        self.assertEqual(out["title"], "solution")
        self.assertEqual(out["/api/solution"][0], {"v": 7}, "роут решения не исполняется (импорт helper.py)")
        self.assertEqual(out["/healthz"], {"ok": True}, "платформа не добавила /healthz решению")
        self.assertNotIn("/api/ping", out["routes"], "нейтральный пример просачивается в решение")
        # решение без app → 503 SolutionRuntimeError; решение, падающее на импорте → 503 с типом, без текста
        for src, err in (("x = 1\n", "SolutionRuntimeError"),
                         ("raise ValueError('s3cret-token')\n", "SolutionValueError")):
            (sol / "api" / "main.py").write_text(src)
            out = run()
            self.assertEqual(out["/healthz"], [{"ok": False, "error": err}, 503])
            self.assertNotIn("/api/ping", out["routes"], "сломанное решение молча подменено нейтральной страницей")
            self.assertNotIn("s3cret-token", json.dumps(out))

    def test_solution_fixture_from_b2_scenario_is_served_by_loader(self):
        """Шаг 7c сценария B2 деплоит самостоятельный API решения (`e2e/tests/lab/b2-runtime/
        solution_7c_api.py`), а не копию платформенного загрузчика: живой run7 падал именно на
        ошибочной фикстуре — копия загрузчика рекурсивно импортировала себя. Тест берёт ту же фикстуру
        через её helper (не ручную копию в тесте) и проверяет, что реальный загрузчик обслуживает её
        как есть: /healthz 200 добавляет платформа, /api/deployed отдаёт маркер 7c, /api/ping делает
        настоящий SELECT 1 (fake-HTTP фиксирует запрос), а при отказе базы отвечает 503, не выдавая успех.
        Отдельно проверяется контракт статики: решение само отдаёт собранный frontend — index по / и
        /assets/* из BI_STATIC_DIR (живой run9: страница /bi/ после deploy была 404 без этой раздачи)."""
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        stubs = self.tmp / "stubs" / "fastapi"
        stubs.mkdir(parents=True)
        # роут — объект с .path, как в реальном FastAPI: по нему загрузчик решает, добавлять ли /healthz
        (stubs / "__init__.py").write_text(
            "class _Route:\n"
            "    def __init__(self, path, fn): self.path = path; self.fn = fn\n"
            "class FastAPI:\n"
            "    def __init__(self, **kw): self.routes = []; self.title = kw.get('title', '')\n"
            "    def get(self, path, **k):\n"
            "        def deco(f): self.routes.append(_Route(path, f)); return f\n"
            "        return deco\n"
            "    def add_api_route(self, path, f, **k): self.routes.append(_Route(path, f))\n"
            "    def mount(self, path, *a, **k): self.routes.append(_Route(path, None))\n")
        (stubs / "responses.py").write_text(
            "def JSONResponse(body, status_code=None): return (body, status_code)\n"
            "class FileResponse:\n    def __init__(self, path, *a, **k): self.path = path\n")
        (stubs / "staticfiles.py").write_text("class StaticFiles:\n    def __init__(self, **k): pass\n")
        fake_srv = self.tmp / "fake_urlopen.py"
        # fake: фиксирует фактический запрос решения в FAKE_CAPTURE.<режим>; ok — ответ ClickHouse `1`, http — 401
        fake_srv.write_text(
            "import io, json, os, pathlib, urllib.error\n"
            "def urlopen(req, timeout=None):\n"
            "    m = os.environ['FAKE_MODE']\n"
            "    h = {k.lower(): v for k, v in req.headers.items()}\n"
            "    pathlib.Path(os.environ['FAKE_CAPTURE'] + '.' + m).write_text(json.dumps({'url': req.full_url,\n"
            "        'method': req.method, 'user': h.get('x-clickhouse-user'), 'key': h.get('x-clickhouse-key'),\n"
            "        'body': req.data.decode()}))\n"
            "    if m == 'http':\n"
            "        raise urllib.error.HTTPError(req.full_url, 401, 'err', {}, io.BytesIO(b'password rejected'))\n"
            "    class R:\n"
            "        def __init__(s, b): s.status = 200; s.b = b\n"
            "        def read(s, n=-1): return s.b\n"
            "        def __enter__(s): return s\n"
            "        def __exit__(s, *a): return False\n"
            "    return R(b'1\\n')\n")
        # фикстура шага 7c — тот же файл и тот же helper, что у сценария на ВМ
        fixture_dir = HERE.parents[1] / "e2e" / "tests" / "lab" / "b2-runtime"
        sys.path.insert(0, str(fixture_dir))
        try:
            from solution_fixture import write_solution_api
        finally:
            sys.path.remove(str(fixture_dir))
        sol = self.tmp / "solution"
        write_solution_api(sol / "api")
        # layout снимка bi-deploy: собранный frontend рядом с api/ (BI_STATIC_DIR); решение отдаёт его само
        static = sol / "static"
        (static / "assets").mkdir(parents=True)
        (static / "index.html").write_text('<div id="root"></div>', encoding="utf-8")
        (static / "assets" / "app.js").write_text("console.log('7c')", encoding="utf-8")
        captured = self.tmp / "cap.json"
        out_path = self.tmp / "out.json"
        runner = self.tmp / "run_fixture.py"
        runner.write_text(
            "import json, os, pathlib, runpy, sys, urllib.request\n"
            "sys.path.insert(0, " + repr(str(stubs.parent)) + ")\n"
            "sys.path.insert(0, " + repr(str(fake_srv.parent)) + ")\n"
            "import fake_urlopen\n"
            "urllib.request.urlopen = fake_urlopen.urlopen\n"
            "ns = runpy.run_path(" + repr(str(HERE / 'bi' / 'api' / 'main.py')) + ", run_name='bi_main')\n"
            "routes = {r.path: r.fn for r in ns['app'].routes}\n"
            "out = {'title': ns['app'].title, 'routes': sorted(routes),\n"
            "       'index_path': str(routes['/']().path),\n"
            "       'healthz': routes['/healthz'](), 'deployed': routes['/api/deployed']()}\n"
            "for mode in ('ok', 'http'):\n"
            "    os.environ['FAKE_MODE'] = mode\n"
            "    out['ping_' + mode] = list(routes['/api/ping']())\n"
            "pathlib.Path(os.environ['FAKE_OUT']).write_text(json.dumps(out, default=str))\n")
        pwd = "s3cret-candidate"
        env = {"HOME": str(self.tmp), "TMPDIR": str(self.tmp), "PATH": os.environ.get("PATH", ""),
               "BI_SOLUTION_DIR": str(sol), "BI_STATIC_DIR": str(sol / "static"),
               "BI_FALLBACK_STATIC_DIR": str(self.tmp / "none"),
               # env сервиса bi: пароль candidate под тем же именем, что отдаёт compose
               "CLICKHOUSE_CANDIDATE_PASSWORD": pwd, "BI_CLICKHOUSE_HOST": "clickhouse",
               "BI_CLICKHOUSE_PORT": "8123", "FAKE_CAPTURE": str(captured), "FAKE_OUT": str(out_path)}
        r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, env=env, cwd=self.tmp, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = json.loads(out_path.read_text())
        self.assertEqual(out["title"], "Neral BI Lab — решение 7c", "загружено не то решение")
        self.assertEqual(out["healthz"], {"ok": True}, "фикстура без своего /healthz: платформенный не добавлен")
        self.assertEqual(out["deployed"], {"deployed": "7c"}, "роут решения /api/deployed не обслужен")
        self.assertIn("/", out["routes"], "фикстура не отдаёт index.html (страница BI после deploy — 404)")
        self.assertIn("/assets", out["routes"], "фикстура не монтирует /assets (JS/CSS после deploy — 404)")
        self.assertTrue(out["index_path"].endswith("/static/index.html"),
                        f"index отдан не из BI_STATIC_DIR: {out['index_path']!r}")
        self.assertEqual(out["ping_ok"], [{"ok": True, "value": 1, "error": None}, 200],
                         "ping решения (SELECT 1) не отдал 200/value 1")
        self.assertEqual(out["ping_http"], [{"ok": False, "value": None, "error": "HTTP401"}, 503],
                         "отказ ClickHouse выдан за успех")
        req = json.loads(Path(str(captured) + ".ok").read_text())
        self.assertEqual(req["body"], "SELECT 1", "ping фикстуры не делает реальный SELECT 1")
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["user"], "candidate")
        self.assertEqual(req["key"], pwd, "к ClickHouse ушёл не пароль из env сервиса")
        self.assertNotIn(pwd, req["url"], "пароль в URL")
        for text in (r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"), out_path.read_text()):
            self.assertNotIn(pwd, text, "пароль в выводе")


class BiApiTest(unittest.TestCase):
    """API BI без установки FastAPI: модуль загружается со stub-модулем fastapi в sys.modules (роутинг
    FastAPI не проверяется — packages отсутствуют локально), а HTTP-клиент clickhouse_ping исполняется
    реально с fake urlopen: пароль — только в header, не в URL; недоступность базы → (False, None, тип
    исключения) без текста исключения (в нём может быть адрес/реквизиты), без traceback."""

    def _load(self, fake_srv: Path, env_extra: dict):
        stub = self.tmp / "stubs" / "fastapi"
        stub.mkdir(parents=True, exist_ok=True)
        (stub / "__init__.py").write_text(
            "class FastAPI:\n"
            "    def __init__(self, **kw): self.routes = {}\n"
            "    def get(self, *a, **k):\n"
            "        def deco(f): self.routes[a] = f; return f\n"
            "        return deco\n"
            "    def mount(self, *a, **k): pass\n")
        (stub / "responses.py").write_text(
            "def JSONResponse(body, status_code=None): return (body, status_code)\n"
            "class FileResponse:\n    def __init__(self, *a, **k): pass\n")
        (stub / "staticfiles.py").write_text("class StaticFiles:\n    def __init__(self, **k): pass\n")
        runner = self.tmp / "run_bi.py"
        runner.write_text(
            "import json, os, pathlib, runpy, sys\n"
            "sys.path.insert(0, " + repr(str(stub.parent)) + ")\n"
            "sys.path.insert(0, " + repr(str(fake_srv.parent)) + ")\n"
            "import fake_urlopen, urllib.request\n"
            "urllib.request.urlopen = fake_urlopen.urlopen\n"
            "ns = runpy.run_path(" + repr(str(HERE / "bi" / "api" / "main.py")) + ", run_name='bi_main')\n"
            "fn = ns['clickhouse_ping']\n"
            "out = {}\n"
            "for name, kw in (('ok', {}), ('http', {}), ('net', {}), ('bad', {}), ('nopass', {'password': 'x'})):\n"
            "    os.environ['FAKE_MODE'] = name\n"
            "    try: out[name] = list(fn(**kw))\n"
            "    except Exception as e: out[name] = ['EXC', type(e).__name__]\n"
            "pathlib.Path(os.environ['FAKE_OUT']).write_text(json.dumps(out, default=str))\n")
        return runner

    def test_clickhouse_ping_fake_http(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        fake_srv = self.tmp / "fake_urlopen.py"
        # fake: фиксирует запрос (URL, заголовки, тело) в FAKE_CAPTURE; режим FAKE_MODE: ok / http (401) /
        # net (URLError с паролем в тексте!) / bad (не число); nopass — через аргумент password='x'
        fake_srv.write_text(
            "import io, json, os, pathlib, urllib.error\n"
            "def urlopen(req, timeout=None):\n"
            "    h = {k.lower(): v for k, v in req.headers.items()}\n"
            "    m = os.environ['FAKE_MODE']\n"
            "    pathlib.Path(os.environ['FAKE_CAPTURE'] + '.' + m).write_text(json.dumps({'url': req.full_url, 'method': req.method,\n"
            "        'user': h.get('x-clickhouse-user'), 'key': h.get('x-clickhouse-key'), 'body': req.data.decode()}))\n"
            "    if m == 'http':\n"
            "        raise urllib.error.HTTPError(req.full_url, 401, 'err', {}, io.BytesIO(b'password rejected'))\n"
            "    if m == 'net':\n"
            "        raise urllib.error.URLError('refused http://candidate:' + h.get('x-clickhouse-key', '') + '@clickhouse:8123')\n"
            "    class R:\n"
            "        def __init__(s, b): s.status = 200; s.b = b\n"
            "        def read(s, n=-1): return s.b\n"
            "        def __enter__(s): return s\n"
            "        def __exit__(s, *a): return False\n"
            "    return R(b'1\\n' if m in ('ok', 'nopass') else b'not-a-number')\n")
        runner = self._load(fake_srv, {})
        captured = self.tmp / "cap.json"
        out = self.tmp / "out.json"
        # env — как у сервиса bi в compose (пароль candidate под тем же именем; тест с env из самого compose —
        # test_app_loads_with_env_derived_from_compose_and_pings)
        env = {"CLICKHOUSE_CANDIDATE_PASSWORD": "s3cret-candidate", "BI_CLICKHOUSE_HOST": "clickhouse", "HOME": str(self.tmp),
               "TMPDIR": str(self.tmp), "FAKE_CAPTURE": str(captured), "FAKE_OUT": str(out)}
        r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, env=env, cwd=self.tmp, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        res = json.loads(out.read_text())
        self.assertEqual(res["ok"], [True, 1, ""])
        self.assertEqual(res["http"], [False, None, "HTTP401"], "HTTP-ошибка: код без текста тела")
        self.assertEqual(res["net"], [False, None, "URLError"], "сетевой отказ: только тип исключения, без текста")
        self.assertEqual(res["bad"], [False, None, "BadResponse"])
        self.assertEqual(res["nopass"], [True, 1, ""])
        req = json.loads(Path(str(captured) + ".ok").read_text())
        self.assertEqual(req["key"], "s3cret-candidate", "пароль не в header")
        self.assertEqual(json.loads(Path(str(captured) + ".nopass").read_text())["key"], "x", "явный аргумент password имеет приоритет")
        self.assertEqual(req["user"], "candidate")
        self.assertEqual(req["body"], "SELECT 1")
        self.assertNotIn("s3cret-candidate", req["url"], "пароль в URL")
        self.assertEqual(req["method"], "POST")
        for text in (r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"), out.read_text()):
            self.assertNotIn("s3cret-candidate", text, "пароль в выводе")

    def test_app_loads_with_env_derived_from_compose_and_pings(self):
        """Окружение сервиса bi берётся ИЗ compose (services.bi.environment + solution-env), а не задаётся
        вручную — дефект круга 1: API читал BI_CLICKHOUSE_PASSWORD, которого compose не отдаёт, и на ВМ
        всегда был бы ConfigError/503, а unit с самописным env этого не видел. Значение пароля подставляем
        синтетическое (как делает `docker compose --env-file` для ${CLICKHOUSE_CANDIDATE_PASSWORD}).
        Приложение загружается ровно с этим env и fake HTTP должен увидеть пароль из него."""
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        synthetic = "synthetic-candidate-pwd-7f3a"
        env = {}
        for k, v in COMPOSE["services"]["bi"]["environment"].items():
            # интерполяция ${...} как в compose с --env-file secret.env
            env[k] = re.sub(r"\$\{(\w+)\}", lambda m: synthetic if m.group(1) == "CLICKHOUSE_CANDIDATE_PASSWORD" else "", str(v))
        self.assertEqual(env["CLICKHOUSE_CANDIDATE_PASSWORD"], synthetic)
        self.assertFalse([k for k in env if k.startswith("BI_CLICKHOUSE_PASSWORD")], "compose не должен отдавать BI_* секрет")
        fake_srv = self.tmp / "fake_urlopen.py"
        fake_srv.write_text(
            "import io, json, os, pathlib, urllib.error\n"
            "def urlopen(req, timeout=None):\n"
            "    h = {k.lower(): v for k, v in req.headers.items()}\n"
            "    pathlib.Path(os.environ['FAKE_CAPTURE']).write_text(json.dumps({'url': req.full_url, 'method': req.method,\n"
            "        'user': h.get('x-clickhouse-user'), 'key': h.get('x-clickhouse-key'), 'body': req.data.decode()}))\n"
            "    class R:\n"
            "        def __init__(s, b): s.status = 200; s.b = b\n"
            "        def read(s, n=-1): return s.b\n"
            "        def __enter__(s): return s\n"
            "        def __exit__(s, *a): return False\n"
            "    return R(b'1\\n')\n")
        stub = self.tmp / "stubs" / "fastapi"
        stub.mkdir(parents=True)
        (stub / "__init__.py").write_text(
            "class FastAPI:\n"
            "    def __init__(self, **kw): self.routes = {}\n"
            "    def get(self, *a, **k):\n"
            "        def deco(f): self.routes[a] = f; return f\n"
            "        return deco\n"
            "    def mount(self, *a, **k): pass\n")
        (stub / "responses.py").write_text(
            "def JSONResponse(body, status_code=None): return (body, status_code)\n"
            "class FileResponse:\n    def __init__(self, *a, **k): pass\n")
        (stub / "staticfiles.py").write_text("class StaticFiles:\n    def __init__(self, **k): pass\n")
        captured = self.tmp / "cap.json"
        runner = self.tmp / "run_from_compose.py"
        # приложение загружается с env ТОЛЬКО из compose (+ HOME/TMPDIR процесса, + пути fake) — ничего своего
        runner.write_text(
            "import json, os, pathlib, runpy, sys\n"
            "sys.path.insert(0, " + repr(str(stub.parent)) + ")\n"
            "sys.path.insert(0, " + repr(str(fake_srv.parent)) + ")\n"
            "import fake_urlopen, urllib.request\n"
            "urllib.request.urlopen = fake_urlopen.urlopen\n"
            "ns = runpy.run_path(" + repr(str(HERE / "bi" / "api" / "main.py")) + ", run_name='bi_main')\n"
            "body, status = ns['ping']()\n"
            "pathlib.Path(os.environ['FAKE_OUT']).write_text(json.dumps({'body': body, 'status': status}))\n")
        r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, timeout=60,
                           env=dict(env, HOME=str(self.tmp), TMPDIR=str(self.tmp), FAKE_CAPTURE=str(captured),
                                    FAKE_OUT=str(self.tmp / "out.json")), cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = json.loads((self.tmp / "out.json").read_text())
        self.assertEqual(out, {"body": {"ok": True, "value": 1, "error": None}, "status": 200},
                            "приложение с env из compose не смогло выполнить ping")
        req = json.loads(captured.read_text())
        self.assertEqual(req["key"], synthetic, "к ClickHouse ушёл не тот пароль, что передал compose")
        self.assertNotIn(synthetic, req["url"])
        for text in (r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")):
            self.assertNotIn(synthetic, text, "пароль в выводе")

    def test_ping_route_maps_ok_and_503(self):
        """Роут /api/ping: при ok → 200, при отказе → 503 (fastapi-заглушка возвращает кортеж (args, kwargs))."""
        """Роут /api/ping: при ok → 200, при отказе → 503 (fastapi-заглушка возвращает кортеж (args, kwargs))."""
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        stub = self.tmp / "stubs" / "fastapi"
        stub.mkdir(parents=True)
        (stub / "__init__.py").write_text(
            "class FastAPI:\n"
            "    def __init__(self, **kw): self.routes = {}\n"
            "    def get(self, *a, **k):\n"
            "        def deco(f): self.routes[a] = f; return f\n"
            "        return deco\n"
            "    def mount(self, *a, **k): pass\n")
        (stub / "responses.py").write_text(
            "def JSONResponse(body, status_code=None): return (body, status_code)\n"
            "class FileResponse:\n    def __init__(self, *a, **k): pass\n")
        (stub / "staticfiles.py").write_text("class StaticFiles:\n    def __init__(self, **k): pass\n")
        runner = self.tmp / "run_route.py"
        runner.write_text(
            "import json, runpy, sys\n"
            "sys.path.insert(0, " + repr(str(stub.parent)) + ")\n"
            "ns = runpy.run_path(" + repr(str(HERE / "bi" / "api" / "main.py")) + ", run_name='bi_main')\n"
            "app = ns['app']\n"
            "route = [f for a, f in app.routes.items() if a == ('/api/ping',)][0]\n"
            "out = []\n"
            "for ret in ((True, 1, ''), (False, None, 'URLError')):\n"
            # ping() смотрит clickhouse_ping в globals модуля — подменяем там, а не в копии namespace runpy
            "    route.__globals__['clickhouse_ping'] = lambda password='', _r=ret: _r\n"
            "    out.append(route())\n"
            "print(json.dumps(out))\n")
        r = subprocess.run([sys.executable, "-I", str(runner)], capture_output=True, env={"HOME": str(self.tmp)}, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        body_ok, body_fail = json.loads(r.stdout)  # JSON: кортежи → списки
        self.assertEqual(body_ok, [{"ok": True, "value": 1, "error": None}, 200])
        self.assertEqual(body_fail, [{"ok": False, "value": None, "error": "URLError"}, 503])


if __name__ == "__main__":
    unittest.main()


class BiBuildShTest(unittest.TestCase):
    """build.sh образа builder'а с fake tsc/vite (PATH): инструменты вызываются прямыми путями из
    /platform/node_modules/.bin (не из PATH и не через npm), конфиги — из /platform/build/, результат пишется
    в OUT_DIR — второй аргумент (дефект круга 1: всегда /out, а helper искал /outputs/deploy-*/static),
    cwd = /work, где лежат копия исходников и symlink node_modules → /platform/node_modules."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-bi-build-"))
        # макет образа: /platform → tmp/platform, /work → tmp/work; build.sh параметризуем через те же пути
        self.platform = self.tmp / "platform"
        (self.platform / "node_modules" / ".bin").mkdir(parents=True)
        (self.platform / "build").mkdir()
        for f in ("tsconfig.json", "vite.config.mjs"):
            shutil.copy(BI / "build" / f, self.platform / "build" / f)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.calls = self.tmp / "calls.log"
        for tool in ("tsc", "vite"):
            exe = self.platform / "node_modules" / ".bin" / tool
            exe.write_text(f'#!/bin/sh\nprintf "%s cwd=%s args=%s\\n" "{tool}" "$PWD" "$*" >>"{self.calls}"\n'
                           + ('[ -s "$OUT_INDEX" ] && printf x > "$(dirname "$OUT_INDEX")/assets/a.js"\n' if tool == "vite" else ""))
            exe.chmod(0o755)
        self.fake_paths = ["tsc", "vite"]  # в PATH их нет — build.sh обязан использовать прямые пути

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, src: Path, out: Path, ok=True):
        sh = (BI / "build.sh").read_text(encoding="utf-8")
        # абсолютные пути образа заменяем на макет — сам скрипт не меняем (только корни)
        sh = sh.replace("/platform", str(self.platform)).replace("/work", str(self.work))
        out.mkdir(parents=True, exist_ok=True)
        (out / "assets").mkdir(exist_ok=True)
        script = self.tmp / "build.sh"
        script.write_text(sh)
        # PATH — отдельный каталог только с системными утилитами (symlink на sh/cp/ln/ls/rm/mkdir/dirname), без
        # tsc/vite/npm/npx: если build.sh ищет инструменты в PATH — упадёт (прямые пути из node_modules образа —
        # единственный способ). Фильтровать системные каталоги нельзя: в /usr/bin лежат и npx, и sh (дефект круга 2).
        cleanbin = self.tmp / "cleanbin"
        cleanbin.mkdir(exist_ok=True)
        for u in ("sh", "cp", "ln", "ls", "rm", "mkdir", "test", "dirname", "printf"):
            p = shutil.which(u)
            self.assertTrue(p, f"в системе нет {u}")
            if not (cleanbin / u).exists():
                (cleanbin / u).symlink_to(p)
        path = str(cleanbin)
        for tool in ("tsc", "vite", "npm", "npx"):
            self.assertIsNone(shutil.which(tool, path=path), f"в PATH уже есть {tool}")
        env = {**os.environ, "OUT_INDEX": str(out / "index.html"), "PATH": path}
        return subprocess.run(["sh", str(script), str(src), str(out)], env=env, capture_output=True, text=True, timeout=60)

    def _sources(self):
        src = self.tmp / "src-ro"
        shutil.rmtree(src, ignore_errors=True)
        (src / "src").mkdir(parents=True)
        (src / "src" / "main.tsx").write_text("export default 1\n")
        (src / "index.html").write_text("<html><div id=\"root\"></div></html>\n")
        (src / "public").mkdir()
        (src / "public" / "robots.txt").write_text("x")
        return src

    def test_build_uses_direct_tool_paths_platform_config_out_dir_and_node_modules_link(self):
        src = self._sources()
        out = self.tmp / "outputs" / "deploy-abc" / "static"  # OUT_DIR bi-deploy, не /out
        # vite fake пишет результат туда; index.html появляется после «сборки»
        vite = self.platform / "node_modules" / ".bin" / "vite"
        vite.write_text(vite.read_text().replace('[ -s "$OUT_INDEX" ] && printf x', f'cp "{src}/index.html" "$OUT_INDEX" && printf x'))
        r = self._run(src, out)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("tsc "), calls)
        self.assertIn(f"cwd={self.work}", calls[0], "build.sh не переходит в /work")
        # tsconfig — копия платформенного в /work (include: ["src"] разрешается относительно каталога tsconfig:
        # /work/src), а не /platform/build/tsconfig.json (его include смотрел бы в /platform/build/src)
        self.assertIn("--noEmit -p " + str(self.work / "tsconfig.json"), calls[0], "tsconfig не из /work — include уйдёт в /platform/build/src")
        self.assertEqual((self.work / "tsconfig.json").read_text(), (self.platform / "build" / "tsconfig.json").read_text(), "tsconfig в /work не равен платформенному")
        self.assertIn(f"cwd={self.work}", calls[1])
        self.assertIn("--config " + str(self.platform / "build" / "vite.config.mjs"), calls[1], "vite config не из /platform/build/")
        self.assertIn(f"--outDir {out}", calls[1], "OUT_DIR (второй аргумент) не передан vite")
        self.assertIn("--emptyOutDir", calls[1])
        self.assertTrue((out / "index.html").is_file() and (out / "assets" / "a.js").is_file(), "результат не в OUT_DIR")
        self.assertFalse((self.tmp / "out").exists(), "build.sh писал в /out вместо OUT_DIR")
        # исходники скопированы в /work (включая public/), symlink node_modules → platform
        self.assertTrue((self.work / "src" / "main.tsx").is_file())
        self.assertTrue((self.work / "public" / "robots.txt").is_file())
        self.assertEqual((self.work / "node_modules").is_symlink() and (self.work / "node_modules").resolve(),
                         (self.platform / "node_modules").resolve())
        # исходники (ro bind) не изменены
        self.assertFalse((src / "node_modules").exists())

    def test_build_fails_when_tools_missing_or_sources_incomplete(self):
        # tsc «падает» (как при ошибках типов) → build.sh nonzero, vite не вызывается, «результат» не принимается
        tsc = self.platform / "node_modules" / ".bin" / "tsc"
        tsc.write_text("#!/bin/sh\nexit 2\n")
        out = self.tmp / "outputs" / "deploy-x" / "static"
        r = self._run(self._sources(), out)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.calls.exists() and any(l.startswith("vite") for l in self.calls.read_text().splitlines()))
        # нет index.html → отказ до инструментов
        tsc.write_text('#!/bin/sh\nprintf "tsc\\n" >>"' + str(self.calls) + '"\n')
        src = self._sources()
        (src / "index.html").unlink()
        r = self._run(src, out)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.calls.exists() and self.calls.read_text().strip())

    def test_build_sh_never_uses_npm_or_path_tools(self):
        sh = (BI / "build.sh").read_text(encoding="utf-8")
        self.assertNotRegex(sh, r"(?m)^\s*(npm|npx|yarn|pnpm)\b", "build.sh запускает npm (lifecycle-скрипты решения)")
        self.assertRegex(sh, r'"\$NODE/tsc"', "tsc вызывается не прямым путём")
        self.assertRegex(sh, r'"\$NODE/vite" build', "vite вызывается не прямым путём")
        # tsconfig: копия платформенного в /work + -p /work/tsconfig.json; -p /platform/build/tsconfig.json запрещён
        self.assertIn("cp /platform/build/tsconfig.json /work/tsconfig.json", sh)
        self.assertIn("-p /work/tsconfig.json", sh)
        self.assertNotIn("tsc\" --noEmit -p /platform/build/tsconfig.json", sh, "tsconfig вызывается из /platform/build: include уйдёт в /platform/build/src")
        self.assertIn("/platform/build/vite.config.mjs", sh)
        self.assertIn('OUT=${2:-/out}', sh)
        self.assertIn('--outDir "$OUT"', sh)
        self.assertIn("ln -sfn /platform/node_modules /work/node_modules", sh)


class BiPathsTest(unittest.TestCase):
    """Связь путей: lab.sh bi-deploy (helper-контейнеры пишут /solution/next → current/{api,static}) ↔ compose
    (bi: bi-solution:/solution:ro, BI_SOLUTION_DIR, BI_STATIC_DIR) ↔ загрузчик (main.py: SOLUTION/api/main.py,
    STATIC/index.html) ↔ Dockerfile ENV (те же значения по умолчанию). Рассогласование = вечный fallback
    к нейтральному примеру (дефект круга 1: runtime искал /solution/api, снимок лежал в /solution/current/api)."""

    def test_solution_layout_consistent_helper_compose_runtime_dockerfile(self):
        compose = yaml.safe_load((RUNTIME / "compose.yml").read_text(encoding="utf-8"))
        bi = compose["services"]["bi"]
        env = bi["environment"]
        # "${LAB_BI_SOLUTION:-bi-solution}:/solution:ro" → target/ro; источник — rsplit справа
        vols = {v.rsplit(":", 2)[1]: v.rsplit(":", 2) for v in bi["volumes"]}
        sol_mount = vols["/solution"]
        self.assertEqual(sol_mount[2], "ro", "том решения для runtime должен быть :ro")
        self.assertIn("bi-solution}", sol_mount[0], "источник тома решения не bi-solution")
        self.assertEqual(vols["/outputs"][2], "ro")
        root = env["BI_SOLUTION_DIR"]
        self.assertEqual(root, "/solution/current", "layout снимка: lab.sh bi-deploy переключает current/")
        self.assertEqual(env["BI_STATIC_DIR"], root + "/static")
        # Dockerfile: те же ENV по умолчанию
        df = (BI / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn(f"BI_STATIC_DIR={root}/static", df)
        self.assertIn(f"BI_SOLUTION_DIR={root}", df)
        # lab.sh: snapshot пишет /solution/next/{api,static}, switch → mv next current, rollback → previous→current
        lab = LAB_SH.read_text(encoding="utf-8")
        self.assertIn("tar -xf - -C /solution/next/api", lab)
        self.assertIn("/solution/next/static", lab)
        self.assertIn("mv next current", lab)
        self.assertIn("mv previous current", lab)
        # загрузчик читает ровно эти пути: SOLUTION/api/main.py и STATIC/index.html, fallback — /app/static
        api = (BI / "api" / "main.py").read_text(encoding="utf-8")
        self.assertIn('SOLUTION / "api" / "main.py"', api)
        self.assertIn('STATIC / "index.html"', api)
        # значения по умолчанию в загрузчике = layout, который переключает lab.sh (/solution/current)
        self.assertRegex(api, r'BI_STATIC_DIR", "' + re.escape(root + "/static") + r'"', "BI_STATIC_DIR default ≠ layout")
        self.assertRegex(api, r'BI_SOLUTION_DIR", "' + re.escape(root) + r'"', "BI_SOLUTION_DIR default ≠ layout")
        self.assertIn("BI_FALLBACK_STATIC_DIR", api)
        # compose volume names: lab.sh монтирует neral-lab_bi-solution / neral-lab_bi-outputs — те же имена,
        # что объявлены в compose (project neral-lab)
        self.assertIn("bi-solution", compose["volumes"])
        self.assertIn("bi-outputs", compose["volumes"])
        self.assertEqual(compose["name"], "neral-lab")

    def test_compose_binds_can_be_overridden_but_lab_uses_compose_names(self):
        """LAB_BI_SOLUTION/OUTPUTS в base.env могут задать bind-каталоги (рецепт стенда/владелец 10001): lab.sh
        bi-deploy должен монтировать те же имена, что compose, иначе снимок уйдёт в другой том."""
        compose = yaml.safe_load((RUNTIME / "compose.yml").read_text(encoding="utf-8"))
        bi = compose["services"]["bi"]
        names = {v.rsplit(":", 2)[0] for v in bi["volumes"]}
        self.assertEqual(names, {"${LAB_BI_SOLUTION:-bi-solution}", "${LAB_BI_OUTPUTS:-bi-outputs}"}, names)
        self.assertEqual(names, {"${LAB_BI_SOLUTION:-bi-solution}", "${LAB_BI_OUTPUTS:-bi-outputs}"}, names)
        lab = LAB_SH.read_text(encoding="utf-8")
        self.assertNotIn("neral-lab_bi-", lab, "lab.sh хардкодит имена томов вместо источников из compose config")
        self.assertIn("bi_vol() {", lab)
        self.assertIn("config --format json", lab)

class BiDeployTest(LabShTest):
    """lab.sh bi-deploy с fake docker: allowlist (symlink/лишние файлы/package.json — отказ ДО docker),
    offline builder (--network none, --user 10001, cap-drop ALL, no-new-privileges, лимиты, исходники :ro),
    ошибка builder'а не трогает прежний результат, успех переключает next→current и перезапускает только bi,
    неготовность после переключения — откат previous→current. Хост ничего из решения не исполняет."""

    def _solution(self, **extra) -> Path:
        sol = Path(tempfile.mkdtemp(prefix="lab-bi-sol-", dir=self.tmp))
        (sol / "api").mkdir(parents=True)
        (sol / "api" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
        (sol / "frontend" / "src").mkdir(parents=True)
        (sol / "frontend" / "src" / "main.tsx").write_text("export default 1\n")
        (sol / "frontend" / "index.html").write_text("<html></html>\n")
        for rel, content in extra.items():
            p = sol / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        return sol

    def _runs(self):
        """Вызовы docker run (список argv) без compose-вызовов."""
        return [c for c in self.argv_calls() if c[0] == "run"]

    def _releases(self):
        """Имена release в state/bi/releases (пусто, если каталога нет) — для проверки «отказ ничего не создал»."""
        rel = self.state / "bi" / "releases"
        return sorted(p.name for p in rel.iterdir()) if rel.exists() else []

    def _mode_docker(self, mode: str):
        """fake docker: ps bi — healthy/unhealthy по FAKE_BI_HEALTH; контейнер builder'а (argv содержит
        /platform/build.sh — с путём: шаблон « build.sh » не совпадал с `exec /platform/build.sh /work`, слэш перед
        именем, и rc builder'а не доходил — дефект круга 2) — FAKE_BUILDER_RC; compose up — FAKE_UP_RC (по
        умолчанию 0). Хвост вставляется ПОСЛЕ базового FAKE_DOCKER (заменять «exit 0» внутри нельзя: в базовом fake
        есть exit 0 в ветке compose config — круг 1 ревью: сломанный fake не возвращал rc builder'а, и тест
        «builder failed» проходил на чужом отказе)."""
        fake = self.bindir / "docker"
        head = FAKE_DOCKER.rsplit("\nexit 0", 1)[0]  # без последнего exit 0
        fake.write_text(head + f'''
[[ "$1" == compose && " ${{*}} " == *" ps "* && " ${{*}} " == *" bi "* ]] && {{ printf "%s" "${{FAKE_BI_HEALTH:-healthy}}"; exit 0; }}
[[ "$1" == compose && " ${{*}} " == *" up "* ]] && exit "${{FAKE_UP_RC:-0}}"
[[ "$1" == run && " ${{*}} " == *"/platform/build.sh "* ]] && exit "${{FAKE_BUILDER_RC:-0}}"
exit 0''')  # config-ветка остаётся из базового FAKE_DOCKER (в т.ч. FAKE_COMPOSE_CONFIG), ps/up/build.sh — здесь

    def test_activation_capture_receives_actual_build_and_rollback_pipes(self):
        """Real lab.sh, fixed synthetic Docker producers; no solution code is executed."""
        scripts = str(HERE.parent / "scripts")
        with mock.patch.object(sys, "path", [scripts] + sys.path):
            import activate_solution
            import activation_diagnostics
            import collect_diagnostics
        self._make_state()
        for mode in ("success", "build-failure", "rollback-failure"):
            with self.subTest(mode=mode):
                self._mode_docker("ok")
                fake = self.bindir / "docker"
                script = fake.read_text()
                script = script.replace(
                    '&& exit "${FAKE_BUILDER_RC:-0}"',
                    '&& { printf "TypeScript error\\n  continuation\\n"; printf "builder stderr\\n" >&2; exit "${FAKE_BUILDER_RC:-0}"; }')
                script = script.replace(
                    '&& exit "${FAKE_UP_RC:-0}"',
                    '&& { printf "restart/rollback error\\n" >&2; exit "${FAKE_UP_RC:-0}"; }')
                fake.write_text(script)
                env = dict(self.env, FAKE_BUILDER_RC="1" if mode == "build-failure" else "0",
                           FAKE_UP_RC="1" if mode == "rollback-failure" else "0")
                attempt = activation_diagnostics.Attempt(self.state, "own", "a" * 40)
                try:
                    code = activate_solution._run_platform(
                        ["bash", str(LAB_SH), "bi-deploy", str(self._solution())], env, 10, "bi_deploy")
                finally:
                    attempt.finish(False)
                self.assertEqual(code, 0 if mode == "success" else 1)
                text = "".join(record["text"] for record in attempt.doc["records"])
                self.assertIn("TypeScript error\n  continuation\n", text)
                self.assertIn("builder stderr", text)
                if mode == "rollback-failure":
                    self.assertIn("restart/rollback error", text)
                    self.assertIn("откат:", text)
                sources = activation_diagnostics.read_sources(self.state, "own")
                self.assertTrue(sources["bi-build"]["records"])
                self.assertNotIn("s3cret-candidate", text)

    def test_refuses_symlink_extra_files_and_package_json_before_docker(self):
        self._make_state()
        self._mode_docker("ok")
        bad_cases = {
            "symlink": lambda s: (s / "api" / "evil.py").symlink_to("/etc/passwd"),
            "symlink-dir": lambda s: (s / "frontend" / "src" / "lib").symlink_to("/etc"),  # каталог-ссылка не каталог
            "symlink-dir-empty": lambda s: (s / "frontend" / "public").symlink_to("/usr/share"),
            "root symlink": lambda s: (shutil.move(str(s), str(s) + "-real"), s.symlink_to(s.name + "-real")),
            "package.json": lambda s: (s / "frontend" / "package.json").write_text('{"scripts":{"build":"x"}}'),
            "vite.config": lambda s: (s / "frontend" / "vite.config.ts").write_text("export default {}"),
            "extra top-level": lambda s: (s / "Dockerfile").write_text("FROM x"),
            "src/package.json": lambda s: (s / "frontend" / "src" / "package.json").write_text("{}"),
            "node_modules": lambda s: (s / "frontend" / "src" / "node_modules" / "x.js").parent.mkdir(parents=True) or (s / "frontend" / "src" / "node_modules" / "x.js").write_text("x"),
            "api/.env": lambda s: (s / "api" / ".env").write_text("SECRET=1"),
        }
        for name, mutate in bad_cases.items():
            with self.subTest(name):
                self.log.write_text("")
                sol = self._solution()
                mutate(sol)
                r = self.run_lab("bi-deploy", str(sol))
                self.assertEqual(r.returncode, 1, f"{name}: {r.stdout}{r.stderr}")
                self.assertIn("allowlist" if name != "root symlink" else "symlink", r.stderr, name)
                self.assertEqual(self._runs(), [], f"{name}: docker run вызван несмотря на отказ")
                self.assertFalse((self.state / "bi" / "releases").exists() and any((self.state / "bi" / "releases").iterdir()),
                                 f"{name}: release создан несмотря на отказ")
        # нет main.py — отказ без docker
        self.log.write_text("")
        sol = self.tmp / "nomain"
        sol.mkdir()
        r = self.run_lab("bi-deploy", str(sol))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self._runs(), [])

    def test_builder_runs_offline_nonroot_limited_and_switches(self):
        self._make_state()
        self._mode_docker("ok")
        sol = self._solution(**{"api/helper.py": "V = 1\n", "frontend/public/logo.svg": "<svg/>"})
        r = self.run_lab("bi-deploy", str(sol))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("задеплоено", r.stdout)
        runs = self._runs()
        self.assertEqual(len(runs), 5, runs)  # storage-prepare, builder, snapshot, switch, cleanup outputs
        prep, builder, snapshot, switch, cleanup = runs
        # 3. подготовка storage — единственный root-контейнер деплоя: ТОЛЬКО sh с mkdir/chmod/chown корней томов,
        #    решение не смонтировано, без сети. uid 0 с --cap-drop ALL НЕ может chown (нет CAP_CHOWN) — preparer
        #    получает ровно одну добавленную capability CHOWN; все остальные контейнеры деплоя — без добавленных caps
        self.assertEqual(prep[prep.index("--user") + 1], "0:0", "подготовка томов должна быть явно от root")
        self.assertIn("--network", prep); self.assertEqual(prep[prep.index("--network") + 1], "none")
        self.assertEqual(prep[prep.index("--cap-drop") + 1], "ALL")
        self.assertEqual(prep[prep.index("--cap-add") + 1], "CHOWN", "preparer без CAP_CHOWN: chown от uid 0 запрещён, fresh volume остаётся root:root")
        self.assertNotIn("--privileged", prep)
        self.assertIn("no-new-privileges", prep)
        self.assertEqual(prep[-1].count("--cap-add"), 0, "cap-add не в argv")
        for c, name in ((builder, "builder"), (snapshot, "snapshot"), (switch, "switch"), (cleanup, "cleanup")):
            self.assertNotIn("--cap-add", c, f"{name}: добавленные caps нужны только preparer'у")
            self.assertEqual(c[c.index("--cap-drop") + 1], "ALL", name)
        # chmod 755 ДО chown и только для root-владельца: после chown uid 0 не владелец, chmod потребовал бы
        # CAP_FOWNER (в т.ч. на повторном деплое, когда том уже uid 10001 — тогда только chown)
        script = prep[-1]
        self.assertLess(script.index("chmod 755"), script.index("chown 10001:10001"), "chmod после chown требует CAP_FOWNER")
        self.assertIn('if [ "$(stat -c %u "$d")" = 0 ]; then chmod 755 "$d"; fi; chown 10001:10001 "$d"', script)
        self.assertNotIn("chmod -R", script, "рекурсивный chmod корня тома трогает снимок решения (не только корень)")
        self.assertFalse(any(str(sol) in a or "releases" in a for a in prep), "подготовка storage видит решение")
        self.assertNotIn("node", script); self.assertNotIn("python", script); self.assertNotIn("build.sh", script)
        # источник томов — фактические имена из volumes.<source>.name compose config, не логические bi-solution/bi-outputs
        self.assertIn("neral-lab_bi-outputs:/outputs", prep)
        self.assertIn("neral-lab_bi-solution:/solution", prep)
        self.assertFalse(any(a in ("bi-solution:/solution", "bi-outputs:/outputs") for a in prep), "монтируется логическое имя = ДРУГОЙ том, runtime видит пустоту")
        # 4. builder: без сети, uid 10001, cap-drop ALL, no-new-privileges, лимиты; исходники — НЕ bind'ом из
        #    state (там 0700 хоста) и не каталогом решения, а tar-потоком stdin; вывод — staging в bi-outputs
        self.assertEqual(builder[builder.index("--user") + 1], "10001:10001")
        for flag, val in (("--network", "none"), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
                          ("--memory", "1g"), ("--memory-swap", "1g"), ("--pids-limit", "128"), ("--cpus", "1")):
            self.assertIn(flag, builder, f"{flag} нет в docker run builder'а")
            self.assertEqual(builder[builder.index(flag) + 1], val, flag)
        self.assertNotIn("--privileged", builder)
        self.assertIn("-i", builder, "builder не получает tar-поток stdin")
        self.assertFalse(any(a.endswith(":/work:ro") for a in builder), "исходники bind'ятся в /work (0700 хоста недоступен uid 10001)")
        self.assertFalse(any(str(sol) in a for a in builder), "каталог решения смонтирован в builder напрямую")
        self.assertFalse(any("releases" in a for a in builder), "release из state смонтирован в builder (0700 хоста)")
        self.assertEqual(builder[builder.index("-c") - 1], "neral-lab/bi-builder:1", "образ builder'а не из .env.example")
        # источники томов = volumes.<source>.name из compose config (fake: source=bi-solution, name=neral-lab_bi-solution),
        # не хардкод и не логическое имя
        self.assertIn("neral-lab_bi-outputs:/outputs", builder)
        script = builder[-1]
        self.assertIn("tar -xf - -C /work/src-ro", script)
        self.assertIn("exec /platform/build.sh /work/src-ro /outputs/deploy-", script)  # OUT_DIR — staging тома
        self.assertNotIn("/out", script.replace("/outputs", ""), "build.sh пишет мимо staging (/out)")
        self.assertNotIn("npm ", script)
        self.assertNotIn("python", script)
        self.assertTrue(all("--network" in c and "none" in c for c in runs), "какой-то контейнер деплоя с сетью")
        self.assertTrue(all("--user" in c for c in runs), "контейнер деплоя без явного --user")
        # в argv хоста нет секретов и путей решения
        for s_ in ("s3cret-candidate", "s3cret-loader", "pw-postgres"):
            self.assertNotIn(s_, " ".join(" ".join(c) for c in self.argv_calls()))
        # копия release (0700 владельца хоста — в контейнеры уходит tar'ом) содержит только allowlist-файлы
        releases = self.state / "bi" / "releases"
        release = next(releases.iterdir())
        self.assertEqual(releases.stat().st_mode & 0o777, 0o700)
        self.assertEqual(release.stat().st_mode & 0o777, 0o700)
        copied = sorted(str(p.relative_to(release)) for p in release.rglob("*") if p.is_file())
        self.assertEqual(copied, ["api/helper.py", "api/main.py", "frontend/index.html", "frontend/public/logo.svg", "frontend/src/main.tsx"])
        self.assertRegex(release.name, r"^\d{8}T\d{6}Z\.\d+$", "release id: секунды + pid — уникален и без collide")
        # 5. снимок: api — tar stdin в next/api, static — из staging; проверка результата builder'а до переключения
        self.assertEqual(snapshot[snapshot.index("--user") + 1], "10001:10001")
        self.assertIn("neral-lab_bi-outputs:/outputs:ro", snapshot)  # источник из compose config (fake), не хардкод
        self.assertIn("neral-lab_bi-solution:/solution", snapshot)
        self.assertIn("neral-lab_bi-solution:/solution", switch)
        self.assertIn("neral-lab_bi-outputs:/outputs", cleanup)
        self.assertIn("test -s /outputs/deploy-", snapshot[-1])
        self.assertIn("tar -xf - -C /solution/next/api", snapshot[-1])
        self.assertIn("cp -R /outputs/deploy-", snapshot[-1])
        self.assertIn("/solution/next/static", snapshot[-1])
        self.assertFalse(any("releases" in a for a in snapshot), "release из state смонтирован в snapshot-контейнер")
        # 6. переключение: previous←current, current←next (layout /solution/current — как ищет runtime)
        self.assertEqual(switch[switch.index("--user") + 1], "10001:10001")
        self.assertIn("neral-lab_bi-solution:/solution", switch)
        self.assertIn("mv current previous", switch[-1])
        self.assertIn("mv next current", switch[-1])
        self.assertIn("rm -rf /outputs/deploy-", cleanup[-1])
        # после переключения перезапускается только bi и ждётся healthy
        ups = [c for c in self.argv_calls() if c[0] == "compose" and "up" in c]
        self.assertEqual(len(ups), 1, ups)
        self.assertTrue("bi" in ups[0] and "--no-deps" in ups[0] and "--force-recreate" in ups[0], ups[0])
        self.assertEqual(len([c for c in self.argv_calls() if c[0] == "compose" and "ps" in c and "bi" in c]), 1)

    def test_first_deploy_unhealthy_removes_failed_current_for_neutral_fallback(self):
        """Первый деплой (previous нет): неготовность → неудачный current убирается в failed/, том без current
        → runtime отвечает нейтральным примером платформы (не сломанным снимком); bi перезапущен, healthy;
        в выводе точный результат отката, код 1."""
        self._make_state()
        sleepdir = self.tmp / "sleepbin"
        sleepdir.mkdir()
        (sleepdir / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (sleepdir / "sleep").chmod(0o755)
        self.env["PATH"] = f"{sleepdir}:{self.env['PATH']}"
        # unhealthy на первый up после переключения (ups == 0 в журнале до него), healthy — после отката
        fake = self.bindir / "docker"
        # fake docker считает `compose up` по журналу argv (ps bi отвечает unhealthy после 1-го up, healthy после 2-го)
        fake.write_text(FAKE_DOCKER.rsplit("\nexit 0", 1)[0] + r'''
ups=$(tr "\0" "\n" <"$FAKE_LOG" | grep -c "^up$"); ups=$((ups - 1))  # текущий вызов ps уже в журнале? нет: ps ≠ up
[[ "$1" == compose && " $* " == *" ps "* && " $* " == *" bi "* ]] && { if ((ups >= 1)); then printf healthy; else printf unhealthy; fi; exit 0; }
exit 0''')
        r = self.run_lab("bi-deploy", str(self._solution()))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("не стала healthy", r.stderr)
        self.assertIn("откат:", r.stderr)
        self.assertNotIn("восстановлен", r.stderr, "первый деплой: нечего восстанавливать — нейтральный пример, не «восстановлено»")
        rollback = " ".join(self._runs()[-1])
        self.assertIn("if [ -d previous ]; then mv current failed; mv previous current; else mv current failed; fi", rollback)
        self.assertIn("rm -rf failed", rollback)
        self.assertIn("ls", rollback)
        ups = [c for c in self.argv_calls() if c[0] == "compose" and "up" in c]
        self.assertEqual(len(ups), 2, "после отката bi не перезапущен")
        self.assertNotIn("задеплоено", r.stdout)

    def test_volumes_taken_from_compose_config_not_hardcoded(self):
        """LAB_BI_SOLUTION/OUTPUTS в base.env (bind-каталоги ВМ): compose config отдаёт type=bind, source=путь хоста
        (без top-level volumes.<name>) — lab.sh монтирует путь, те же, что смонтирует runtime; иначе снимок уйдёт
        в именованный том, которого у bi нет."""
        self._make_state()
        self._mode_docker("ok")
        self.env["FAKE_BI_VOL_SOLUTION"] = "/srv/bi/solution"
        self.env["FAKE_BI_VOL_OUTPUTS"] = "/srv/bi/outputs"
        r = self.run_lab("bi-deploy", str(self._solution()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mounts = sorted({a for c in self._runs() for a in c if a.endswith(":/solution") or a.endswith(":/outputs") or a.endswith(":/outputs:ro")})
        self.assertEqual(mounts, ["/srv/bi/outputs:/outputs", "/srv/bi/outputs:/outputs:ro", "/srv/bi/solution:/solution"], mounts)
        self.assertFalse(any("neral-lab_bi-" in a or "bi-solution:/" in a for c in self._runs() for a in c), "хардкод neral-lab_bi-* или логическое имя использован")

    def test_bi_vol_resolves_named_volume_actual_name_and_bind(self):
        """Поведенчески, через сам bi-deploy (bi_vol — внутренняя функция lab.sh): fake docker отдаёт `compose config
        --format json` из файла FAKE_COMPOSE_CONFIG в реалистичной схеме (long syntax). Named volume задаётся
        логическим source (bi-solution), фактическое имя — volumes.<source>.name: монтировать логическое имя =
        создать ДРУГОЙ том (дефект круга 3: runtime видел пустоту). Bind — type=bind, source=путь. Отсутствие
        имени/типа/монтирования — отказ ДО docker run, без release, прежний результат не тронут."""
        self._make_state()
        self._mode_docker("ok")  # config-ветка базового fake читает FAKE_COMPOSE_CONFIG, ps bi/up — из _mode_docker
        sol = self._solution()
        named = {"name": "neral-lab", "services": {"bi": {"volumes": [
            {"type": "volume", "source": "bi-solution", "target": "/solution", "read_only": True},
            {"type": "volume", "source": "bi-outputs", "target": "/outputs", "read_only": True}]}},
            "volumes": {"bi-solution": {"name": "neral-lab_bi-solution"}, "bi-outputs": {"name": "neral-lab_bi-outputs"},
                        "clickhouse-data": {"name": "neral-lab_clickhouse-data"}}}
        bind = {"name": "neral-lab", "services": {"bi": {"volumes": [
            {"type": "bind", "source": "/srv/bi/solution", "target": "/solution", "read_only": True},
            {"type": "volume", "source": "bi-outputs", "target": "/outputs"}]}},
            "volumes": {"bi-outputs": {"name": "neral-lab_bi-outputs"}}}
        # логическое имя без volumes.<name>.name — не хардкодить <project>_<name>, а отказать
        no_name = {"name": "neral-lab", "services": {"bi": {"volumes": [
            {"type": "volume", "source": "bi-solution", "target": "/solution"},
            {"type": "volume", "source": "bi-outputs", "target": "/outputs"}]}}, "volumes": {}}
        # логический source совпадает с фактическим (без project-префикса) — тоже корректно
        same = {"name": "bi", "services": {"bi": {"volumes": [
            {"type": "volume", "source": "bi-solution", "target": "/solution"},
            {"type": "volume", "source": "bi-outputs", "target": "/outputs"}]}},
            "volumes": {"bi-solution": {"name": "bi-solution"}, "bi-outputs": {"name": "bi-outputs"}}}
        broken = {
            "no name": {"name": "neral-lab", "services": {"bi": {"volumes": [{"type": "volume", "source": "bi-solution", "target": "/solution"}]}}, "volumes": {}},
            "unknown type": {"name": "neral-lab", "services": {"bi": {"volumes": [{"type": "tmpfs", "target": "/solution"}]}}},
            "no mount": {"name": "neral-lab", "services": {"bi": {"volumes": []}}},
            "no type": {"name": "neral-lab", "services": {"bi": {"volumes": [{"source": "x", "target": "/solution"}]}}},
            "no source": {"name": "neral-lab", "services": {"bi": {"volumes": [{"type": "volume", "target": "/solution"}]}}},
        }
        cfg = self.tmp / "compose-config.json"
        self.env["FAKE_COMPOSE_CONFIG"] = str(cfg)
        for name, conf, mounts_expect in (
                ("named", named, {"neral-lab_bi-solution:/solution", "neral-lab_bi-outputs:/outputs"}),
                ("bind", bind, {"/srv/bi/solution:/solution", "neral-lab_bi-outputs:/outputs"}),
                ("same", same, {"bi-solution:/solution", "bi-outputs:/outputs"})):
            with self.subTest(name):
                self.log.write_text("")
                cfg.write_text(json.dumps(conf))
                r = self.run_lab("bi-deploy", str(sol))
                self.assertEqual(r.returncode, 0, f"{name}: {r.stdout}{r.stderr}")
                # источник тома без суффикса :ro (snapshot монтирует outputs:ro) — это то, что ушло в `docker run -v`
                mounts = {a[:-3] if a.endswith(":ro") else a
                          for c in self._runs() for a in c
                          if a.endswith(":/solution") or a.endswith(":/outputs") or a.endswith(":/outputs:ro")}
                self.assertEqual(mounts, mounts_expect)
        for name, conf in broken.items():
            with self.subTest(name):
                self.log.write_text("")
                cfg.write_text(json.dumps(conf))
                releases_before = self._releases()
                r = self.run_lab("bi-deploy", str(sol))
                self.assertEqual(r.returncode, 1, f"{name}: {r.stdout}{r.stderr}")
                self.assertIn("не удалось определить тома bi", r.stderr, name)
                self.assertEqual(self._runs(), [], f"{name}: docker run вызван с неопределённым томом")
                self.assertEqual(self._releases(), releases_before, f"{name}: release создан при отказе bi_vol (до копирования)")

    def test_builder_failure_keeps_previous_result(self):
        self._make_state()
        self._mode_docker("fail")
        self.env["FAKE_BUILDER_RC"] = "2"
        r = self.run_lab("bi-deploy", str(self._solution()))
        self.assertEqual(r.returncode, 1)
        self.assertIn("прежний результат продолжает работать", r.stderr)
        runs = self._runs()
        self.assertEqual(len(runs), 2, runs)  # storage-prepare + builder; snapshot/switch не было
        self.assertFalse(any("mv next current" in " ".join(c) for c in runs))
        self.assertEqual([c for c in self.argv_calls() if c[0] == "compose" and "up" in c], [], "bi перезапущен после ошибки builder'а")

    def test_unhealthy_after_switch_rolls_back_to_previous(self):
        self._make_state()
        self._mode_docker("fail")
        self.env["FAKE_BI_HEALTH"] = "unhealthy"
        sleepdir = self.tmp / "sleepbin"
        sleepdir.mkdir()
        (sleepdir / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (sleepdir / "sleep").chmod(0o755)
        self.env["PATH"] = f"{sleepdir}:{self.env['PATH']}"
        r = self.run_lab("bi-deploy", str(self._solution()))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("не стала healthy", r.stderr)
        self.assertIn("откат: НЕ выполнен: после отката BI не healthy", r.stderr, "нет точного статуса отката")
        self.assertIn("BI после отката не healthy", r.stdout, "предупреждение о неготовности после отката проглочено")
        self.assertNotIn("восстановлен", r.stderr, "откат не выполнен, а обещано «восстановлен»")
        runs = self._runs()
        rollback = " ".join(runs[-1])
        self.assertIn("mv current failed", rollback)
        self.assertIn("mv previous current", rollback)
        ups = [c for c in self.argv_calls() if c[0] == "compose" and "up" in c]
        self.assertEqual(len(ups), 2, "после отката bi не перезапущен")  # новый + после отката
        self.assertNotIn("задеплоено", r.stdout)


class LocalAcceptanceTest(unittest.TestCase):
    """Локальная приёмка (local_acceptance.py) без Playwright, сети и браузера.

    Проверяются ровно те места ревью L1, где прошлый прогон врал: доверенная подготовка
    browser-input (только кандидатские реквизиты), доверенный контроль страницы, безопасные
    сообщения (без текста страницы) и вход Airflow на двойнике страницы (404/500/неожиданная
    страница/неверный пароль). Сам браузерный прогон — L2 в ограниченном контейнере.
    """

    PLATFORM_VALUES = ("pg-secret-value", "fernet-secret-value", "webserver-secret-value",
                       "loader-secret-value", "bcrypt-secret-value")

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("local_acceptance", HERE / "local_acceptance.py")
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def _state(self, tmp, **overrides):
        """state runtime как его создаёт lab.sh init: платформенные и кандидатские поля."""
        state = Path(tmp) / "state"
        state.mkdir()
        values = {
            "POSTGRES_PASSWORD": "pg-secret-value",
            "AIRFLOW_FERNET_KEY": "fernet-secret-value",
            "AIRFLOW_WEBSERVER_SECRET_KEY": "webserver-secret-value",
            "CLICKHOUSE_LOADER_PASSWORD": "loader-secret-value",
            "LAB_BASIC_AUTH_HASH": "$2a$bcrypt-secret-value",
            "AIRFLOW_USERNAME": "candidate",
            "AIRFLOW_PASSWORD": "airflow-secret-value",
            "CLICKHOUSE_CANDIDATE_PASSWORD": "clickhouse-candidate-value",
            "LAB_BASIC_AUTH_USER": "candidate",
        }
        values.update(overrides)
        lines = ["%s='%s'" % (key, value) for key, value in values.items() if value is not None]
        (state / "secret.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
        page_password = state / "page-password"
        page_password.write_text("page-secret-value\n", encoding="utf-8")
        page_password.chmod(0o600)
        return state

    def test_dotenv_reads_single_quoted_literal_and_page_password_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "secret.env").write_text(
                "CLICKHOUSE_CANDIDATE_PASSWORD='pa$word'\nAIRFLOW_USERNAME=u\n", encoding="utf-8")
            values = self.module.parse_dotenv(state / "secret.env")
            self.assertEqual(values["CLICKHOUSE_CANDIDATE_PASSWORD"], "pa$word")
            self.assertEqual(values["AIRFLOW_USERNAME"], "u")
            page_password = state / "page-password"
            page_password.write_text("page-secret\n", encoding="utf-8")
            page_password.chmod(0o600)
            self.assertEqual(self.module.read_page_password(state), "page-secret")
            page_password.chmod(0o644)
            with self.assertRaises(self.module.AcceptanceError):
                self.module.read_page_password(state)

    def test_platform_secrets_absent_but_candidate_password_is_not_platform(self):
        secret_env = {"CLICKHOUSE_LOADER_PASSWORD": "loader-value", "POSTGRES_PASSWORD": "pg-value"}
        self.module.assert_no_platform_secrets("<p>только реквизиты candidate</p>", secret_env)
        self.assertNotIn("CLICKHOUSE_CANDIDATE_PASSWORD", self.module.PLATFORM_SECRET_KEYS)
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self.module.assert_no_platform_secrets("<p>loader-value</p>", secret_env)
        self.assertNotIn("loader-value", str(caught.exception), "значение секрета попало в ошибку")

    # --- browser-input: только кандидатские реквизиты (ревью L1, п. 1) ---

    def test_prepare_input_keeps_only_candidate_credentials(self):
        """В browser-input нет платформенных значений: его можно монтировать недоверенному браузеру."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            out = Path(tmp) / "browser-input"
            names = self.module.prepare_input(state, out)
            self.assertEqual(names, sorted([self.module.INPUT_ENV, self.module.INPUT_PASSWORD]))
            values = self.module.parse_dotenv(out / self.module.INPUT_ENV)
            self.assertEqual(set(values), set(self.module.CANDIDATE_KEYS))
            files = "".join((out / name).read_text(encoding="utf-8") for name in names)
            for platform_value in self.PLATFORM_VALUES:
                self.assertNotIn(platform_value, files, "платформенный секрет попал в browser-input")
            for name in names:
                self.assertEqual(stat.S_IMODE((out / name).stat().st_mode), 0o600, name)
            self.assertEqual(self.module.read_input(out)["page_password"], "page-secret-value")

    def test_prepare_input_refuses_git_worktree_and_foreign_files(self):
        """browser-input вне git; посторонние файлы в каталоге — отказ, а не молчаливое смешение."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            worktree = Path(tmp) / "copy"
            (worktree / ".git").mkdir(parents=True)  # основная копия: .git — каталог
            (worktree / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.prepare_input(state, worktree / "browser-input")
            self.assertIn("вне git", str(caught.exception))
            self.assertFalse((worktree / "browser-input").exists(), "каталог создан до отказа")
            # .git без HEAD — не репозиторий (пустой каталог не делает путь рабочей копией)
            stray = Path(tmp) / "stray"
            (stray / ".git").mkdir(parents=True)
            self.assertEqual(len(self.module.prepare_input(state, stray / "browser-input")), 2)
            out = Path(tmp) / "browser-input"
            out.mkdir()
            (out / "page.html").write_text("чужая страница", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.prepare_input(state, out)
            self.assertIn("page.html", str(caught.exception))

    def test_prepare_input_requires_every_candidate_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp, AIRFLOW_PASSWORD=None)
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.prepare_input(state, Path(tmp) / "browser-input")
            self.assertIn("AIRFLOW_PASSWORD", str(caught.exception))

    def test_read_input_refuses_whole_state_or_foreign_files(self):
        """Смонтирован целый state или лишние файлы — отказ, а не «прочитали что нашли»."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_input(state)
            self.assertIn("secret.env", str(caught.exception))
            self.assertNotIn("pg-secret-value", str(caught.exception))
            with self.assertRaises(self.module.AcceptanceError):
                self.module.read_input(Path(tmp) / "нет-такого")

    def test_read_input_refuses_platform_or_unknown_fields(self):
        """Платформенное поле или лишний ключ в browser-input — отказ (и без значения в тексте)."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / self.module.INPUT_PASSWORD).write_text("page-secret-value\n", encoding="utf-8")
            env = out / self.module.INPUT_ENV
            env.write_text("POSTGRES_PASSWORD='pg-secret-value'\n", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_input(out)
            self.assertIn("POSTGRES_PASSWORD", str(caught.exception))
            self.assertNotIn("pg-secret-value", str(caught.exception))
            env.write_text("LAB_BASIC_AUTH_USER=candidate\nEXTRA_KEY=1\n", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_input(out)
            self.assertIn("EXTRA_KEY", str(caught.exception))

    # --- check-page: доверенный контроль страницы (ревью L1, п. 1) ---

    def test_check_page_requires_text_and_no_platform_secrets(self):
        """Проверку утечки делает хост: браузерный контейнер платформенных секретов не получает."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            page = "<h1>Задание: маркетинговые источники и выручка</h1>"
            with mock.patch.object(self.module, "fetch_page", return_value=(200, page)):
                self.assertEqual(self.module.check_page(state, "http://127.0.0.1:18080"), 200)
            with mock.patch.object(self.module, "fetch_page", return_value=(404, "")):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.check_page(state, "http://127.0.0.1:18080")
                self.assertIn("404", str(caught.exception))
            with mock.patch.object(self.module, "fetch_page", return_value=(200, "<h1>чужая страница</h1>")):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.check_page(state, "http://127.0.0.1:18080")
                self.assertIn("текста задания", str(caught.exception))
            leaked = page + "<p>loader-secret-value</p>"
            with mock.patch.object(self.module, "fetch_page", return_value=(200, leaked)):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.check_page(state, "http://127.0.0.1:18080")
                self.assertIn("CLICKHOUSE_LOADER_PASSWORD", str(caught.exception))
                self.assertNotIn("loader-secret-value", str(caught.exception))

    def test_fetch_page_puts_credentials_in_header_not_url(self):
        """Пароль страницы — только в заголовке запроса: не в argv хоста и не в URL."""
        seen = {}

        class Response:
            status = 200

            def read(self):
                return "маркетинговые источники".encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            return Response()

        with mock.patch.object(self.module.urllib.request, "urlopen", fake_urlopen):
            status, html = self.module.fetch_page("http://127.0.0.1:18080", "candidate", "page-pw")
        self.assertEqual(status, 200)
        self.assertIn("маркетинговые источники", html)
        self.assertEqual(seen["url"], "http://127.0.0.1:18080/")
        self.assertNotIn("page-pw", seen["url"])
        expected = base64.b64encode(b"candidate:page-pw").decode("ascii")
        self.assertEqual(seen["auth"], "Basic " + expected)

    def test_fetch_page_maps_http_error_without_body(self):
        with mock.patch.object(self.module.urllib.request, "urlopen",
                               side_effect=self.module.urllib.error.HTTPError(
                                   "http://127.0.0.1:18080/", 401, "Unauthorized", {}, None)):
            self.assertEqual(self.module.fetch_page("http://127.0.0.1:18080", "candidate", "pw"), (401, ""))
        with mock.patch.object(self.module.urllib.request, "urlopen",
                               side_effect=self.module.urllib.error.URLError("connection refused")):
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.fetch_page("http://127.0.0.1:18080", "candidate", "pw")
            self.assertNotIn("pw", str(caught.exception))

    # --- безопасные сообщения и сводка (ревью L1, п. 3) ---

    def test_safe_url_drops_query_userinfo_and_fragment(self):
        self.assertEqual(self.module.safe_url("https://user:pw@caddy:8080/bi/?token=secret#frag"),
                         "https://caddy:8080/bi/")
        self.assertEqual(self.module.safe_url("not a url"), "<URL не разобран>")

    def test_safe_url_keeps_only_fixed_route_class(self):
        """Путь запроса контролируется страницей: печатается только известный префикс маршрута."""
        self.assertEqual(self.module.safe_url("http://caddy:8080/clickhouse/play/?x=page-secret"),
                         "http://caddy:8080/clickhouse/")
        # секрет в динамической части пути не выводится, даже если префикс известен
        self.assertEqual(self.module.safe_url("http://caddy:8080/airflow/dags/page-secret/"),
                         "http://caddy:8080/airflow/")
        self.assertEqual(self.module.safe_url("http://caddy:8080/assets/page-secret.js"),
                         "http://caddy:8080 <иной маршрут>")
        self.assertEqual(self.module.safe_url("http://caddy:8080"), "http://caddy:8080/")

    def test_summary_has_no_page_text_or_query(self):
        """Текст консоли/DOM контролируется страницей: в сводку попадают только счётчики и URL."""
        handlers = {}

        class FakePage:
            def on(self, event, handler):
                handlers[event] = handler

        events = self.module.BrowserEvents().attach(FakePage())
        handlers["console"](types.SimpleNamespace(type="error", text="page-secret-value"))
        handlers["console"](types.SimpleNamespace(type="warning", text="page-secret-value"))
        handlers["pageerror"](Exception("page-secret-value"))
        handlers["requestfailed"](types.SimpleNamespace(
            method="GET", url="https://caddy:8080/bi/data?token=page-secret-value"))
        handlers["response"](types.SimpleNamespace(
            status=404, url="http://user:pw@caddy:8080/bi/?q=page-secret-value"))
        summary = "\n".join(events.summary())
        self.assertIn("console errors: 1", summary)
        self.assertIn("page errors: 1", summary)
        self.assertIn("failed requests: 1", summary)
        self.assertIn("HTTP >= 400: 1", summary)
        self.assertIn("https://caddy:8080/bi/", summary)
        for leaked in ("page-secret-value", "token=", "user:pw", "Exception", "bi/data"):
            self.assertNotIn(leaked, summary, "в сводку попал контролируемый страницей текст")

    # --- вход Airflow: форма → submit → authenticated UI (ревью L1, п. 2) ---

    class FakeAirflowPage:
        """Двойник страницы Airflow: без Playwright, но с реальным порядком шагов входа."""

        def __init__(self, module, goto_status=200, login_form=True, login_succeeds=True,
                     authenticated=None):
            self.module = module
            self.goto_status = goto_status
            self.login_form = login_form
            self.login_succeeds = login_succeeds
            self.authenticated = login_form if authenticated is None else authenticated
            self.filled = []
            self.clicks = 0
            self.waits = 0
            self.url = "about:blank"

        def goto(self, url, wait_until=None):
            self.url = url + "login/?next=/airflow/" if self.login_form else url + "home"
            return types.SimpleNamespace(status=self.goto_status)

        def wait_for_selector(self, selector, timeout=None):
            if not (self.login_form and selector in self.module.LOGIN_FORM_SELECTORS):
                raise RuntimeError("selector not found: %s" % selector)

        def fill(self, selector, value):
            self.filled.append(selector)

        def locator(self, selector):
            return self.FakeLocator(self, selector)

        def wait_for_timeout(self, milliseconds):
            self.waits += 1

        class FakeLocator:
            def __init__(self, page, selector):
                self.page = page
                self.selector = selector
                self.first = self

            def count(self):
                if self.selector in ("form input[type=submit], form button[type=submit]",):
                    return 1 if self.page.login_form else 0
                if self.selector == self.page.module.LOGIN_FORM_SELECTORS[1]:
                    return 1 if self.page.login_form else 0
                if self.selector == self.page.module.AUTHENTICATED_MARKER:
                    return 1 if self.page.authenticated else 0
                return 0

            def click(self):
                self.page.clicks += 1
                if not self.page.login_succeeds:
                    return
                self.page.login_form = False
                self.page.url = "http://caddy:8080/airflow/home"

            def inner_text(self):
                return "page-secret-value"

    def _airflow(self, page):
        self.module._airflow_login(page, "http://caddy:8080", "candidate", "airflow-secret-value")

    def _page(self, **kwargs):
        return self.FakeAirflowPage(self.module, **kwargs)

    def test_airflow_login_rejects_404_and_500_without_form(self):
        """Исходная 404/500 — отказ: раньше любой URL без /login засчитывался как выполненный вход."""
        for status in (404, 500):
            with self.subTest(status=status):
                page = self._page(goto_status=status)
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self._airflow(page)
                self.assertIn(str(status), str(caught.exception))
                self.assertEqual(page.filled, [], "поля заполнялись на странице ошибки")
                self.assertEqual(page.clicks, 0)

    def test_airflow_login_rejects_unexpected_page(self):
        page = self._page(login_form=False)
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self._airflow(page)
        self.assertIn("нет формы входа", str(caught.exception))
        self.assertEqual(page.clicks, 0, "submit выполнен без формы входа")

    def test_airflow_login_rejects_wrong_password_after_real_submit(self):
        """Неверный пароль: форма осталась → отказ, но submit действительно выполнялся."""
        page = self._page(login_succeeds=False)
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self._airflow(page)
        self.assertIn("форма входа осталась", str(caught.exception))
        self.assertEqual(page.clicks, 1)
        self.assertEqual(page.filled, list(self.module.LOGIN_FORM_SELECTORS))

    def test_airflow_login_requires_authenticated_ui(self):
        """Уход с /login без признаков входа — не PASS: нужна навигация с выходом."""
        page = self._page(login_succeeds=True, authenticated=False)
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self._airflow(page)
        self.assertNotIn("page-secret-value", str(caught.exception))
        self.assertIn("authenticated UI", str(caught.exception))

    def test_airflow_login_passes_after_submit_and_authenticated_ui(self):
        page = self._page(login_succeeds=True)
        self._airflow(page)
        self.assertEqual(page.clicks, 1)
        self.assertEqual(page.filled, list(self.module.LOGIN_FORM_SELECTORS))

    # --- браузерный прогон: закрытие ресурсов на ошибке (ревью L1, п. 3) ---

    def test_run_browser_closes_context_and_browser_on_error(self):
        closed = []

        class FakePage:
            url = "about:blank"

            def on(self, event, handler):
                pass

            def goto(self, url, wait_until=None):
                self.url = url
                return types.SimpleNamespace(status=200)

            def content(self):
                return "<h1>нет маркера задания</h1>"

        class FakeContext:
            def new_page(self):
                return FakePage()

            def close(self):
                closed.append("context")

        class FakeBrowser:
            def new_context(self, **kwargs):
                self.credentials = kwargs.get("http_credentials")
                return FakeContext()

            def close(self):
                closed.append("browser")

        browser = FakeBrowser()

        class FakeChromium:
            def launch(self, **kwargs):
                return browser

        class FakePlaywright:
            chromium = FakeChromium()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: FakePlaywright()
        package = types.ModuleType("playwright")
        package.sync_api = sync_api

        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            out = Path(tmp) / "browser-input"
            self.module.prepare_input(state, out)
            output = io.StringIO()
            with mock.patch.dict(sys.modules, {"playwright": package, "playwright.sync_api": sync_api}), \
                    contextlib.redirect_stdout(output):
                with self.assertRaises(self.module.AcceptanceError):
                    self.module.run_browser(out, "http://caddy:8080", None, None)
        self.assertEqual(closed, ["context", "browser"], "ресурсы не закрыты при падении")
        self.assertEqual(browser.credentials, {"username": "candidate", "password": "page-secret-value"})

    # --- внешний HTTPS-вход: доверенный CA вместо отключения проверки TLS (блок E0, #37) ---

    # Самостоятельный тестовый CA (публичный сертификат без ключа): настоящий PEM, чтобы
    # проверялся и разбор файла, и TLS-контекст стандартной библиотеки (без сети).
    CA_PEM = (
        "-----BEGIN CERTIFICATE-----\n"
        "MIIDFzCCAf+gAwIBAgIUCAXqYjwlgRVwdGUWxoQeTEaTcUAwDQYJKoZIhvcNAQEL\n"
        "BQAwGzEZMBcGA1UEAwwQbGFiLXRlc3QtZml4dHVyZTAeFw0yNjEyMDgwNzUzNDha\n"
        "Fw0zNjEyMDUwNzUzNDhaMBsxGTAXBgNVBAMMEGxhYi10ZXN0LWZpeHR1cmUwggEi\n"
        "MA0GCSqGSIb3DQEBAQUAA4IBDwAwggEKAoIBAQCln+27DR3V1dhMGvxxuxyTGgUf\n"
        "/1B1Ticrve6kYXM6PswAyWFKTOcX550w5hTrzhH5caUH9I5AOikYPTAYDo6BPWmU\n"
        "j3TzEeUdgNtz2W9BPiiQB1YJiC4zywAPo1tstKLnHXTbOLZe8lU26VzDaRTfr6Bk\n"
        "r06426wbCedBCSwWGMXoMwB9KzXbiMngCFl6baGbVMgRHtLdhpM9M8VlDV1nj8zs\n"
        "nva87o1zcvKUgW5nm0yZAF7dnz4yJRpWMMS48zMt9QS90DCFzczpzPIhANAK9Yj8\n"
        "ZUGugUzIvY3g0tsABFvXSPIDdil2U0PTTVbt5cbO/c3qvpRjg3xbcanae5lDAgMB\n"
        "AAGjUzBRMB0GA1UdDgQWBBQsE68Htb+fHJt2gmB56Ym+XDBp/zAfBgNVHSMEGDAW\n"
        "gBQsE68Htb+fHJt2gmB56Ym+XDBp/zAPBgNVHRMBAf8EBTADAQH/MA0GCSqGSIb3\n"
        "DQEBCwUAA4IBAQBL+hgwRaIsXjpEZQAf2dv989+7+SZlQ8ToR7Q4bbljwEnaSjM+\n"
        "XOZk92PhbKOyABYSZP74T7jTQQY9ZBGkWfWpZ0Rg1LPjV0jLgNa37xEJnIXSzg2a\n"
        "Wx2OWUG0boX/vVzYpCmoBCRMk+9bP7LSou/86Y5Glax+JISjjz0Vll7a3SXGfbmc\n"
        "gUaTx9kbyLxbpvzrqY+z6V3EORf3ikx2fm7xcSm58Wyhd7qzsXmdEXgcLf0c+mHU\n"
        "A32a75j2TBZRBSRu7Dmo6mEX6s8qDrs9OA24ojn4NEtS0ULyIWyPOmcENfx6MV9/\n"
        "DqB+aFi0JpLCdEJ4Orri4oohBUo2h+Wr1sfJ\n"
        "-----END CERTIFICATE-----\n"
    )
    DEPLOYED_SHA = "a" * 40
    EXTERNAL_URL = "https://entry.example:8443"

    def _ca(self, tmp, mode=0o444):
        ca = Path(tmp) / "external-entry.crt"
        ca.write_text(self.CA_PEM, encoding="utf-8")
        ca.chmod(mode)
        return ca

    def _fake_playwright(self, order, launched, context_kwargs):
        """Двойник playwright: страница падает на первом шаге, но запуск/контекст уже записаны."""
        class FakePage:
            url = "about:blank"

            def on(self, event, handler):
                pass

            def goto(self, url, wait_until=None):
                self.url = url
                return types.SimpleNamespace(status=200)

            def content(self):
                return "<h1>нет маркера задания</h1>"

        class FakeContext:
            def new_page(self):
                return FakePage()

            def close(self):
                order.append("context.close")

        class FakeBrowser:
            def new_context(self, **kwargs):
                context_kwargs.update(kwargs)
                order.append("context")
                return FakeContext()

            def close(self):
                order.append("browser.close")

        class FakeChromium:
            def launch(self, **kwargs):
                order.append("launch")
                launched.update(kwargs)
                return FakeBrowser()

        class FakePlaywright:
            chromium = FakeChromium()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = lambda: FakePlaywright()
        package = types.ModuleType("playwright")
        package.sync_api = sync_api
        return package, sync_api

    def test_external_route_requires_https_ca_and_full_sha(self):
        """Внешний маршрут принимается только как https на внешний адрес, с CA входа и полным SHA."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            route = self.module.validate_route("external", self.EXTERNAL_URL, str(ca), self.DEPLOYED_SHA)
            self.assertTrue(route.external)
            self.assertEqual(route.scheme, "https")
            self.assertEqual(str(route.ca_file), str(ca))
            cases = (
                (self.EXTERNAL_URL, None, self.DEPLOYED_SHA, "--ca-file"),
                (self.EXTERNAL_URL, str(ca), None, "deployed-sha"),
                (self.EXTERNAL_URL, str(ca), "abc123", "deployed-sha"),
                (self.EXTERNAL_URL, str(ca), "A" * 40, "deployed-sha"),
                ("http://entry.example:8443", str(ca), self.DEPLOYED_SHA, "https"),
                (self.EXTERNAL_URL + "/?x=1", str(ca), self.DEPLOYED_SHA, "query"),
                (self.EXTERNAL_URL + "#frag", str(ca), self.DEPLOYED_SHA, "query"),
                ("https://candidate:secret@entry.example:8443", str(ca), self.DEPLOYED_SHA, "реквизиты"),
            )
            for base_url, ca_file, sha, expected in cases:
                with self.subTest(base_url=base_url, sha=sha):
                    with self.assertRaises(self.module.AcceptanceError) as caught:
                        self.module.validate_route("external", base_url, ca_file, sha)
                    self.assertIn(expected, str(caught.exception))
                    self.assertNotIn("secret", str(caught.exception))

    def test_external_route_refuses_compose_and_loopback_origins(self):
        """Подмена external на внутренний origin/loopback не засчитывается."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            for base_url in ("https://caddy:8080", "https://127.0.0.1:8443",
                             "https://localhost:8443", "https://[::1]:8443"):
                with self.subTest(base_url=base_url):
                    with self.assertRaises(self.module.AcceptanceError) as caught:
                        self.module.validate_route("external", base_url, str(ca), self.DEPLOYED_SHA)
                    self.assertIn("внутренним адресом", str(caught.exception))

    def test_internal_route_is_unchanged_and_refuses_ca_or_https(self):
        """Локальный L2 не ломается: internal — http-origin без CA, как и раньше."""
        route = self.module.validate_route("internal", "http://caddy:8080", None, None)
        self.assertFalse(route.external)
        self.assertEqual(route.base_url, "http://caddy:8080")
        self.assertIsNone(route.ca_file)
        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.validate_route("internal", "http://caddy:8080", str(ca), None)
            self.assertIn("--ca-file", str(caught.exception))
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self.module.validate_route("internal", "https://caddy:8080", None, None)
        self.assertIn("http", str(caught.exception))
        with self.assertRaises(self.module.AcceptanceError) as caught:
            self.module.validate_route("browser-net", "http://caddy:8080", None, None)
        self.assertIn("класс маршрута", str(caught.exception))

    def test_ca_file_refuses_symlink_writable_and_non_pem(self):
        """CA входа — обычный PEM-файл, не ссылка и не writable для группы/других."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            self.assertEqual(str(self.module.read_ca_file(ca)), str(ca))
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_ca_file(Path(tmp) / "нет.crt")
            self.assertIn("нет CA-файла", str(caught.exception))
            link = Path(tmp) / "link.crt"
            link.symlink_to(ca)
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_ca_file(link)
            self.assertIn("ссылкой", str(caught.exception))
            ca.chmod(0o666)
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_ca_file(ca)
            self.assertIn("на запись", str(caught.exception))
            ca.chmod(0o644)
            ca.write_text("это не сертификат\n", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.read_ca_file(ca)
            self.assertIn("PEM", str(caught.exception))
            self.assertNotIn("это не сертификат", str(caught.exception))

    def test_trust_ca_imports_into_nss_and_reads_back(self):
        """CA импортируется в $HOME/.pki/nssdb и read-back подтверждает его наличие."""
        calls = []

        class Result:
            returncode = 0
            stdout = ""

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            result = Result()
            if "-L" in argv:
                result.stdout = "Certificate Nickname\n%s\n" % self.module.NSS_CA_NICKNAME
            return result

        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            home = Path(tmp) / "home"
            home.mkdir()
            with mock.patch.object(self.module.subprocess, "run", fake_run):
                database = self.module.trust_ca_in_nss(ca, home=str(home))
            self.assertEqual(database, home / ".pki" / "nssdb")
            self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o700)
            database_name = "sql:" + str(database)
        self.assertEqual(calls[0], ["certutil", "-N", "--empty-password", "-d", database_name])
        self.assertEqual(calls[1], ["certutil", "-A", "-d", database_name,
                                    "-n", self.module.NSS_CA_NICKNAME, "-t", "C,,", "-i", str(ca)])
        self.assertEqual(calls[2], ["certutil", "-L", "-d", database_name])
        self.assertEqual(len(calls), 3)

    def test_trust_ca_refuses_when_not_in_nss_or_certutil_missing(self):
        """Нет read-back или нет certutil — отказ: браузер не запускается без доверия CA."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = self._ca(tmp)
            home = Path(tmp) / "home"
            home.mkdir()
            empty = types.SimpleNamespace(returncode=0, stdout="")
            with mock.patch.object(self.module.subprocess, "run", return_value=empty):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.trust_ca_in_nss(ca, home=str(home))
            self.assertIn("не найден в NSS-базе", str(caught.exception))
            with mock.patch.object(self.module.subprocess, "run", side_effect=FileNotFoundError("certutil")):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.trust_ca_in_nss(ca, home=str(home))
            self.assertIn("certutil", str(caught.exception))
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.trust_ca_in_nss(ca, home="")
            self.assertIn("HOME", str(caught.exception))
            blocked = Path(tmp) / "blocked"
            blocked.mkdir()
            (blocked / ".pki").write_text("не каталог", encoding="utf-8")
            with self.assertRaises(self.module.AcceptanceError) as caught:
                self.module.trust_ca_in_nss(ca, home=str(blocked))
            self.assertIn("NSS-базы", str(caught.exception))

    def test_evidence_header_has_no_host_url_or_credentials(self):
        """Шапка лога: класс маршрута, UTC и ожидаемый SHA — без URL, хоста, реквизитов и полей cert."""
        external = self.module.Route("external", self.EXTERNAL_URL, "https", Path("/ca/ca.crt"))
        header = self.module.evidence_header(external, self.DEPLOYED_SHA, "2026-12-08T09:00:00Z")
        self.assertEqual(header,
                         "EVIDENCE route_class=external captured_at=2026-12-08T09:00:00Z "
                         "expected_sha=%s scheme=https tls_trust=nss-ca" % self.DEPLOYED_SHA)
        for leaked in ("entry.example", "8443", "ca.crt", "password", "BEGIN CERTIFICATE"):
            self.assertNotIn(leaked, header)
        internal = self.module.Route("internal", "http://caddy:8080", "http", None)
        self.assertEqual(self.module.evidence_header(internal, None, "2026-12-08T09:00:00Z"),
                         "EVIDENCE route_class=internal captured_at=2026-12-08T09:00:00Z "
                         "expected_sha=none scheme=http tls_trust=none")
        self.assertRegex(self.module.utc_now(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_safe_url_and_events_hide_host_for_external_route(self):
        """Во внешнем режиме из сводки сети скрыт и хост: адрес входа задания приватный."""
        self.assertEqual(self.module.safe_url("https://entry.example:8443/bi/?token=secret",
                                              redact_host=True), "https://<origin>/bi/")
        self.assertEqual(self.module.safe_url("https://entry.example:8443/assets/app.js",
                                              redact_host=True),
                         "https://<origin> <иной маршрут>")
        self.assertEqual(self.module.safe_url("http://caddy:8080/bi/"), "http://caddy:8080/bi/")
        handlers = {}

        class FakePage:
            def on(self, event, handler):
                handlers[event] = handler

        events = self.module.BrowserEvents(redact_host=True).attach(FakePage())
        handlers["requestfailed"](types.SimpleNamespace(
            method="GET", url="https://entry.example:8443/bi/data?token=page-secret-value"))
        handlers["response"](types.SimpleNamespace(
            status=503, url="https://entry.example:8443/bi/?q=page-secret-value"))
        summary = "\n".join(events.summary())
        self.assertIn("https://<origin>/bi/", summary)
        self.assertIn("HTTP 503", summary)
        for leaked in ("entry.example", "8443", "page-secret-value", "bi/data"):
            self.assertNotIn(leaked, summary)

    def test_external_run_browser_trusts_ca_before_launch_and_no_tls_bypass(self):
        """CA импортируется до старта браузера; в launch args и контексте нет обхода проверки TLS."""
        order, launched, context_kwargs = [], {}, {}
        package, sync_api = self._fake_playwright(order, launched, context_kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            out = Path(tmp) / "browser-input"
            self.module.prepare_input(state, out)
            ca = self._ca(tmp)

            def fake_trust(ca_file, home=None):
                self.assertEqual(str(ca_file), str(ca))
                order.append("trust")
                return Path(tmp) / "nssdb"

            output = io.StringIO()
            with mock.patch.dict(sys.modules, {"playwright": package, "playwright.sync_api": sync_api}), \
                    mock.patch.object(self.module, "trust_ca_in_nss", side_effect=fake_trust), \
                    contextlib.redirect_stdout(output):
                with self.assertRaises(self.module.AcceptanceError):
                    self.module.run_browser(out, self.EXTERNAL_URL, "starter", self.DEPLOYED_SHA,
                                            route_class="external", ca_file=str(ca),
                                            captured_at="2026-12-08T09:00:00Z")
        self.assertEqual(order[:2], ["trust", "launch"], "CA импортирован не до старта браузера")
        self.assertEqual(order[-2:], ["context.close", "browser.close"], "ресурсы не закрыты при падении")
        self.assertEqual(launched["args"], ["--no-sandbox"], "в args браузера попал TLS-bypass")
        self.assertNotIn("ignore_https_errors", context_kwargs)
        self.assertEqual(context_kwargs["http_credentials"],
                         {"username": "candidate", "password": "page-secret-value"})
        stdout = output.getvalue()
        self.assertIn("EVIDENCE route_class=external captured_at=2026-12-08T09:00:00Z "
                      "expected_sha=%s scheme=https tls_trust=nss-ca" % self.DEPLOYED_SHA, stdout)
        self.assertIn("console errors: 0", stdout)
        self.assertNotIn("entry.example", stdout, "внешний хост попал в лог")
        self.assertNotIn("RESULT PASS", stdout, "падение выдано за PASS")

    def test_internal_run_browser_keeps_local_l2_path(self):
        """Локальный прогон: тот же http-origin, без CA и без subprocess/certutil."""
        order, launched, context_kwargs = [], {}, {}
        package, sync_api = self._fake_playwright(order, launched, context_kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            out = Path(tmp) / "browser-input"
            self.module.prepare_input(state, out)
            output = io.StringIO()
            with mock.patch.dict(sys.modules, {"playwright": package, "playwright.sync_api": sync_api}), \
                    mock.patch.object(self.module, "trust_ca_in_nss") as trust, \
                    mock.patch.object(self.module.subprocess, "run") as subprocess_run, \
                    contextlib.redirect_stdout(output):
                with self.assertRaises(self.module.AcceptanceError):
                    self.module.run_browser(out, "http://caddy:8080", None, None)
        trust.assert_not_called()
        subprocess_run.assert_not_called()
        self.assertEqual(launched["args"], ["--no-sandbox"])
        self.assertIn("EVIDENCE route_class=internal", output.getvalue())
        self.assertIn("tls_trust=none", output.getvalue())

    def test_cli_external_rejects_internal_origin_before_browser_import(self):
        """CLI-валидация срабатывает до импорта playwright: без образа браузера видно причину отказа."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            out = Path(tmp) / "browser-input"
            self.module.prepare_input(state, out)
            ca = self._ca(tmp)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                rc = self.module.main(["browser", "--input", str(out), "--route-class", "external",
                                       "--base-url", "https://caddy:8080", "--ca-file", str(ca),
                                       "--deployed-sha", self.DEPLOYED_SHA])
            self.assertEqual(rc, 1)
            self.assertIn("внутренним адресом", stderr.getvalue())

    def test_check_page_external_uses_ca_and_requires_https(self):
        """Хост-контроль внешнего входа идёт по https с CA входа, а не с отключённой проверкой."""
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(tmp)
            ca = self._ca(tmp)
            page = "<h1>Задание: маркетинговые источники и выручка</h1>"
            seen = {}

            def fake_fetch(base_url, user, password, timeout=30, context=None):
                seen["context"] = context
                return 200, page

            with mock.patch.object(self.module, "fetch_page", side_effect=fake_fetch):
                self.assertEqual(self.module.check_page(state, self.EXTERNAL_URL, str(ca)), 200)
                self.assertIsNotNone(seen["context"], "CA передан не в TLS-контекст")
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.check_page(state, "http://127.0.0.1:18080", str(ca))
                self.assertIn("https", str(caught.exception))
            with mock.patch.object(self.module, "fetch_page", return_value=(401, "")):
                with self.assertRaises(self.module.AcceptanceError) as caught:
                    self.module.check_page(state, self.EXTERNAL_URL)
                self.assertIn("401", str(caught.exception))

    def test_browser_image_provides_certutil_for_trusted_ca(self):
        """CA входа импортируется certutil'ом: это зависимость образа приёмки, а не хоста."""
        dockerfile = (HERE / "images" / "Dockerfile.browser").read_text(encoding="utf-8")
        self.assertIn("libnss3-tools", dockerfile)
        self.assertIn("COPY --chown=acceptance:acceptance runtime/local_acceptance.py", dockerfile)

    def test_fetch_page_uses_given_tls_context(self):
        """Контекст с CA входа передаётся в urlopen; проверка TLS при этом не отключается."""
        seen = {}

        class Response:
            status = 200

            def read(self):
                return "маркетинговые источники".encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None, context=None):
            seen["context"] = context
            return Response()

        context = object()
        with mock.patch.object(self.module.urllib.request, "urlopen", fake_urlopen):
            status, _html = self.module.fetch_page(self.EXTERNAL_URL, "candidate", "page-pw",
                                                   context=context)
        self.assertEqual(status, 200)
        self.assertIs(seen["context"], context)
