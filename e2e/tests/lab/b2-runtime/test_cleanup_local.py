"""Локальная проверка cleanup сценария B2 (neral_platform#9, run2 на A2) — без Docker, pytest и облака.

Дефект run2 (task.log): `finally` сначала переносил временный каталог в keep, затем вызывал `lab.sh destroy`
по старым путям state → FileNotFoundError на открытии журнала, destroy не выполнялся. Здесь тот же модуль
сценария исполняется с фейковыми `lab.sh` и `docker` в PATH (через LAB_REPO) и падающим на `start` сценарием:
проверяется порядок cleanup (диагностика → destroy по старому state → перенос в keep), маскировка секретов
в диагностике и то, что отказ destroy не глушится. Журнал теста и keep остаются на удаляемой ВМ, поэтому
диагностика обязана уйти в stdout теста (remote.sh `tee` → собираемый out/<набор>.log): проверяется, что
stdout содержит причину отказа и не содержит секретов. Запуск: `python3 -m unittest tests.lab.b2-runtime.test_cleanup_local`
из `e2e/` (стандартная библиотека; pytest подменяется заглушкой только если он не установлен).
"""

import io
import os
import contextlib
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCENARIO = HERE / "test_b2_runtime.py"

# сценарий импортирует pytest только ради pytestmark — без установленного pytest подставляем заглушку
if "pytest" not in sys.modules:
    try:
        import pytest  # noqa: F401
    except ImportError:
        stub = types.ModuleType("pytest")

        class _Mark:
            def __getattr__(self, name):
                return lambda *a, **k: None

        stub.mark = _Mark()
        stub.MonkeyPatch = object
        sys.modules["pytest"] = stub

FAKE_LAB_SH = r"""#!/usr/bin/env bash
# фейковый lab.sh: init создаёт state с секретами, start падает как на A2 (airflow-init exit 1), destroy — по флагу
set -euo pipefail
STATE=${LAB_STATE:?}
umask 077
case "$1" in
  init) mkdir -p "$STATE"; printf "LAB_BASIC_AUTH_USER='lab'\n" >"$STATE/base.env"
        printf "POSTGRES_PASSWORD='pg-secret-7f3a'\nCLICKHOUSE_CANDIDATE_PASSWORD='cand-secret-9b1c'\n" >"$STATE/secret.env"
        printf "page-secret-55d1\n" >"$STATE/page-password"; mkdir -p "$STATE/dataset"; echo '{"seed": 42}' >"$STATE/dataset/manifest.json"
        echo "$(date -u +%FT%TZ) init: ok" >"$STATE/lab.log"; echo "init ok" ;;
  start) echo ' Container neral-lab-airflow-init-1 Error service "airflow-init" didn'"'"'t complete successfully: exit 1'; exit 1 ;;
  destroy) [[ ${2:-} == --yes ]] || exit 2; echo "destroy: ${DESTROY_RC:-0}" >>"$FAKE_DIR/calls"; exit "${DESTROY_RC:-0}" ;;
  *) echo "неизвестная команда: $1" >&2; exit 1 ;;
esac
"""

FAKE_DOCKER = r"""#!/usr/bin/env bash
# фейковый docker: compose ps/logs с секретами (как в реальных логах airflow-init: DSN с паролем),
# ps -q clickhouse → ID контейнера, inspect — только нужные поля, cp — файловый error log ClickHouse;
# отказы включаются FAKE_CP_RC/FAKE_INSPECT_RC, отсутствие контейнера — пустым FAKE_CH_CID.
# Контракт Docker проверяется здесь, а не только сравнением константы: compose ps отдаёт остановленный
# контейнер (exited/OOM) только с --all, а inspect принимает RestartCount только как поле верхнего уровня
# (`.State.RestartCount` в ContainerJSON нет — реальный `docker inspect --format` на нём падает).
echo "docker $*" >>"$FAKE_DIR/calls"
case "$1" in
  compose)
    case "$*" in
      *" ps -a "*) printf 'table\nairflow-init\texited\tunhealthy\t1\npostgres\trunning\thealthy\t0\nclickhouse\trunning\thealthy\t0\n' ;;
      *" -q clickhouse"*)
        # compose ps по умолчанию исключает остановленные контейнеры: exited (например OOM) виден только с --all
        if [[ $* == *" --all "* || ${FAKE_CH_STATE:-restarting} != exited ]]; then printf '%s\n' "${FAKE_CH_CID:-}"; fi ;;
      *" logs "*) printf 'airflow-init  | psycopg2.OperationalError: connection to server at "postgres" failed: password authentication failed for user "airflow"\nairflow-init  | conn: postgresql+psycopg2://airflow:pg-secret-7f3a@postgres/airflow\npostgres       | 2026-12-04 FATAL: password authentication failed for user "airflow"\n' ;;
      *) exit 1 ;;
    esac ;;
  inspect) prev=""; fmt=""
           for a in "$@"; do [[ $prev == --format ]] && fmt=$a; prev=$a; done
           [[ $fmt == *'{{.RestartCount}}'* && $fmt != *'.State.RestartCount'* ]] \
             || { echo "inspect: нарушен контракт --format: $fmt" >&2; exit 1; }
           [[ ${FAKE_INSPECT_RC:-0} == 0 ]] || exit "$FAKE_INSPECT_RC"
           printf 'status=%s exit=%s oom=%s restarts=7 error=\n' "${FAKE_CH_STATE:-restarting}" "${FAKE_CH_EXIT:-1}" "${FAKE_CH_OOM:-false}" ;;
  cp) [[ ${FAKE_CP_RC:-0} == 0 ]] || { echo "cp: не удалось прочитать файл" >&2; exit "$FAKE_CP_RC"; }
      cp "$FAKE_DIR/clickhouse-server.err.log" "${@: -1}" ;;
  *) exit 1 ;;
esac
"""

# run4: причина падения ClickHouse пишется только в файловый error log контейнера (`compose logs` её не отдаёт),
# в одной из строк — значение секрета state (маскировка обязательна и здесь)
CH_ERR_LOG = ("2026.12.04 20:59:41.123456 [ 1 ] {} <Error> Application: DB::Exception: Cannot parse config.xml: "
              "Invalid value for query_masking_rules\n"
              "2026.12.04 20:59:41.223456 [ 1 ] {} <Error> Application: DB::Exception: Listen [::]:9000 failed: "
              "Address already in use\n"
              "2026.12.04 20:59:41.323456 [ 3 ] {} <Information> Application: Host 172.19.0.5, password pg-secret-7f3a\n")
CH_CID = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _load_scenario(fake_dir: Path, transform=None):
    """Модуль сценария с LAB_REPO на фейковый runtime (lab.sh есть — первое условие теста).

    `transform` — правка исходника до исполнения: так проверяется красный контроль на прежнем
    Docker-контракте (неверный `--format`, `ps` без `--all`) без второй копии сценария в репозитории."""
    runtime = fake_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "lab.sh").write_text(FAKE_LAB_SH)
    (runtime / "lab.sh").chmod(0o755)
    (runtime / "compose.yml").write_text("name: neral-lab\n")
    os.environ["LAB_REPO"] = str(runtime.parent)
    os.environ["PATH"] = f"{fake_dir}/bin" + os.pathsep + os.environ["PATH"]
    src = SCENARIO.read_text()
    if transform:
        src = transform(src)
    mod = types.ModuleType("b2_scenario_under_test")
    mod.__file__ = str(SCENARIO)
    exec(compile(src, str(SCENARIO), "exec"), mod.__dict__)  # noqa: S102 — исполняется только файл сценария
    mod.LAB = runtime.parent
    mod.RUNTIME = runtime
    return mod


class CleanupLocalTest(unittest.TestCase):
    def setUp(self):
        # исходное окружение снимается ДО подстановки своих значений — тесты не текут друг в друга
        self._env0 = {k: os.environ.get(k) for k in ("PATH", "LAB_REPO", "B2_KEEP_DIR", "FAKE_DIR", "FAKE_CH_CID",
                                                    "FAKE_CH_STATE", "FAKE_CH_EXIT", "FAKE_CH_OOM", "FAKE_CP_RC",
                                                    "FAKE_INSPECT_RC", "DESTROY_RC")}
        self.tmp = Path(tempfile.mkdtemp(prefix="b2-cleanup-local-"))
        self.fake = self.tmp / "fake"
        (self.fake / "bin").mkdir(parents=True)
        docker = self.fake / "bin" / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.fake_dir = self.fake
        (self.fake / "clickhouse-server.err.log").write_text(CH_ERR_LOG)
        os.environ["FAKE_DIR"] = str(self.fake)
        os.environ["FAKE_CH_CID"] = CH_CID
        os.environ["B2_KEEP_DIR"] = str(self.tmp / "keep")

    def tearDown(self):
        for k, v in self._env0.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_failing_scenario(self):
        """Падающий сценарий → (текст исключения, stdout теста) — stdout это то, что pytest отдаёт в out/<набор>.log."""
        mod = _load_scenario(self.fake)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(AssertionError) as cm:
            mod.test_runtime_scenario_on_vm()
        return str(cm.exception), out.getvalue()

    def test_cleanup_runs_destroy_before_move_and_keeps_masked_diagnostics(self):
        out, stdout = self._run_failing_scenario()
        # исходная ошибка сценария видна (start: код 1), а не FileNotFoundError из cleanup
        self.assertIn("lab.sh ('start',): код 1", out)
        self.assertNotIn("FileNotFoundError", out)
        calls = (self.fake / "calls").read_text().splitlines()
        # порядок: диагностика (ps, logs, ID/состояние/error log clickhouse) → destroy — все по старому state,
        # затем каталог перенесён в keep
        self.assertEqual([c.split(" ")[1] if c.startswith("docker") else c for c in calls],
                         ["compose", "compose", "compose", "inspect", "cp", "destroy: 0"])
        keep = Path(os.environ["B2_KEEP_DIR"])
        self.assertTrue((keep / "state" / "secret.env").exists(), "state не сохранён в keep")
        log = (keep / "lab.log").read_text()
        self.assertIn("$ diagnose compose ps: код 0", log)
        self.assertIn("$ diagnose compose logs: код 0", log)
        self.assertIn("airflow-init\texited\tunhealthy\t1", log)
        self.assertIn("password authentication failed", log, "диагностика логов не собрана")
        self.assertIn("$ diagnose compose ps --all -q clickhouse: код 0", log)
        self.assertIn("$ diagnose docker inspect clickhouse: код 0", log)
        self.assertIn("$ diagnose docker cp clickhouse-server.err.log: код 0", log)
        self.assertIn("clickhouse-server.err.log (хвост", log)
        # секреты из state (postgresql DSN в логе airflow-init, FATAL postgres) замаскированы, текст причины — нет
        self.assertNotIn("pg-secret-7f3a", log)
        self.assertNotIn("cand-secret-9b1c", log)
        self.assertNotIn("page-secret-55d1", log)
        self.assertIn("airflow:***@postgres", log)
        # destroy выполнен по старым путям state: lab.sh видел state до переноса
        self.assertIn("destroy: 0", calls[-1])
        # диагностика уходит со ВМ: stdout теста (→ out/<набор>.log стенда) содержит причину отказа airflow-init
        # и exit-код, секреты state — замаскированы; сырой state не печатается
        self.assertIn("$ diagnose compose ps: код 0", stdout)
        self.assertIn("$ diagnose compose logs: код 0", stdout)
        self.assertIn("airflow-init\texited\tunhealthy\t1", stdout)
        self.assertIn("password authentication failed for user \"airflow\"", stdout, "причина не уйдёт в out/<набор>.log")
        self.assertIn("airflow:***@postgres", stdout)
        for secret in ("pg-secret-7f3a", "cand-secret-9b1c", "page-secret-55d1"):
            self.assertNotIn(secret, stdout)
        self.assertNotIn("POSTGRES_PASSWORD=", stdout)
        self.assertIn("[b2-runtime] state и журнал сохранены:", stdout)

    def test_clickhouse_file_error_log_and_state_collected_before_destroy(self):
        # run4: clickhouse в цикле restarting — `compose ps -a`/`logs` причину не содержат, она только в
        # файловом error log контейнера; нужны также ExitCode/OOMKilled
        out, stdout = self._run_failing_scenario()
        steps = [c.split(" ")[1] if c.startswith("docker") else c
                 for c in (self.fake / "calls").read_text().splitlines()]
        self.assertLess(steps.index("inspect"), steps.index("destroy: 0"))
        self.assertLess(steps.index("cp"), steps.index("destroy: 0"))
        log = (Path(os.environ["B2_KEEP_DIR"]) / "lab.log").read_text()
        for text in (log, stdout):
            self.assertIn("$ diagnose compose ps --all -q clickhouse: код 0", text)
            self.assertIn("контейнер 0123456789ab", text)
            # состояние: ExitCode/OOMKilled из `.State`, RestartCount из корня ContainerJSON (не полный inspect)
            self.assertIn("status=restarting exit=1 oom=false restarts=7", text)
            # содержательная причина (её нет в ps/logs) и только она обязана дойти до собираемого out/<набор>.log
            self.assertIn("Cannot parse config.xml", text)
            self.assertIn("Address already in use", text)
            # секрет из файлового лога замаскирован и в журнале, и в stdout
            self.assertNotIn("pg-secret-7f3a", text)
            self.assertIn("password ***", text)
        # сырой файловый лог не остаётся в собираемых артефактах: временный каталог удалён
        self.assertFalse(list(Path(os.environ["B2_KEEP_DIR"]).rglob("clickhouse-server.err.log")),
                         "сырой error log контейнера оставлен в keep")

    def test_clickhouse_exit_code_and_oom_are_reported(self):
        # остановленный контейнер (exited 137, OOM) — именно его и надо диагностировать: compose ps без --all
        # его не показывает, поэтому проверяется не только вывод, но и фактические вызовы inspect/cp до destroy
        os.environ.update(FAKE_CH_STATE="exited", FAKE_CH_EXIT="137", FAKE_CH_OOM="true")
        out, stdout = self._run_failing_scenario()
        calls = (self.fake / "calls").read_text().splitlines()
        steps = [c.split(" ")[1] if c.startswith("docker") else c for c in calls]
        self.assertIn("inspect", steps, "для exited-контейнера inspect не выполнен")
        self.assertIn("cp", steps, "для exited-контейнера docker cp не выполнен")
        self.assertLess(steps.index("inspect"), steps.index("destroy: 0"))
        self.assertLess(steps.index("cp"), steps.index("destroy: 0"))
        self.assertIn("status=exited exit=137 oom=true", stdout)
        self.assertIn("$ diagnose docker cp clickhouse-server.err.log: код 0", stdout)
        self.assertIn("Cannot parse config.xml", stdout)
        self.assertNotIn("pg-secret-7f3a", stdout)
        self.assertEqual(calls[-1], "destroy: 0")

    def test_diagnose_passes_real_docker_contract_for_inspect_format_and_ps_all(self):
        # контракт Docker проверяется по фактическим аргументам: RestartCount — поле верхнего уровня
        # ContainerJSON (`.State.RestartCount` не существует), а остановленный контейнер виден только с --all
        out, stdout = self._run_failing_scenario()
        calls = (self.fake / "calls").read_text().splitlines()
        ps = next(c for c in calls if c.startswith("docker") and c.endswith("q clickhouse"))
        self.assertIn("ps --all -q clickhouse", ps)
        inspect = next(c for c in calls if c.startswith("docker inspect"))
        # запись вызова — одна строка, шаблон в ней содержит пробелы: границы восстанавливаются по ID контейнера
        fmt = inspect.split("--format ", 1)[1].rsplit(" " + CH_CID, 1)[0]
        self.assertIn("{{.RestartCount}}", fmt)
        self.assertNotIn(".State.RestartCount", fmt)
        self.assertIn("контейнер ", stdout)

    def test_fake_rejects_state_restartcount_format(self):
        # красный контроль: прежний контракт `{{.State.RestartCount}}` реальный docker inspect отклоняет как
        # несуществующее поле → fake тоже отказывает кодом 1, т.е. тест ловит контракт, а не сравнивает строку
        old = 'restarts={{.RestartCount}}'
        replaced = 'restarts={{.State.RestartCount}}'
        self.assertIn(old, SCENARIO.read_text(), "красный контроль применим только к текущему контракту")
        mod = _load_scenario(self.fake, transform=lambda src: src.replace(old, replaced))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(AssertionError):
            mod.test_runtime_scenario_on_vm()
        text = out.getvalue()
        self.assertIn("$ diagnose docker inspect clickhouse: код 1", text)
        self.assertIn("нарушен контракт --format", text)
        self.assertNotIn("status=restarting", text, "состояние получено при отвергнутом шаблоне inspect")
        self.assertIn("destroy: 0", (self.fake / "calls").read_text().splitlines()[-1])

    def test_fake_hides_exited_container_without_ps_all(self):
        # красный контроль пункта 2: прежний `compose ps -q clickhouse` (без --all) для exited/OOM-контейнера
        # даёт пустой ID, и файловый error log не собирается — значит fake действительно моделирует остановку
        old = '"ps", "--all", "-q", "clickhouse"'
        replaced = '"ps", "-q", "clickhouse"'
        self.assertIn(old, SCENARIO.read_text(), "красный контроль применим только к текущему контракту")
        os.environ.update(FAKE_CH_STATE="exited", FAKE_CH_EXIT="137", FAKE_CH_OOM="true")
        mod = _load_scenario(self.fake, transform=lambda src: src.replace(old, replaced))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(AssertionError):
            mod.test_runtime_scenario_on_vm()
        text = out.getvalue()
        self.assertIn("контейнер не найден", text)
        self.assertNotIn("$ diagnose docker inspect clickhouse", text)
        self.assertNotIn("Cannot parse config.xml", text)
        self.assertEqual((self.fake / "calls").read_text().splitlines()[-1], "destroy: 0")

    def test_clickhouse_inspect_and_cp_failure_do_not_block_destroy(self):
        os.environ.update(FAKE_INSPECT_RC="1", FAKE_CP_RC="1")
        out, stdout = self._run_failing_scenario()
        # отказ каждого шага виден явно (код) и не глушится
        self.assertIn("$ diagnose docker inspect clickhouse: код 1", stdout)
        self.assertIn("$ diagnose docker cp clickhouse-server.err.log: код 1", stdout)
        self.assertIn("cp: не удалось прочитать файл", stdout)
        self.assertIn("clickhouse-server.err.log: не получен", stdout)
        # адресная очистка всё равно выполнена, state сохранён для разбора
        self.assertEqual((self.fake / "calls").read_text().splitlines()[-1], "destroy: 0")
        self.assertTrue(Path(os.environ["B2_KEEP_DIR"], "state", "secret.env").exists())
        self.assertNotIn("pg-secret-7f3a", stdout)

    def test_missing_clickhouse_container_does_not_block_destroy(self):
        os.environ["FAKE_CH_CID"] = ""
        out, stdout = self._run_failing_scenario()
        self.assertIn("$ diagnose compose ps --all -q clickhouse: код 0", stdout)
        self.assertIn("контейнер не найден", stdout)
        steps = [c.split(" ")[1] if c.startswith("docker") else c
                 for c in (self.fake / "calls").read_text().splitlines()]
        self.assertEqual(steps, ["compose", "compose", "compose", "destroy: 0"])

    def test_scalar_value_normalizes_quoted_64bit_integers(self):
        """Живой run6 на A2: после успешной загрузки raw сверка счётчиков падала `'3000' == 3000` —
        ClickHouse в JSONCompact отдаёт 64-битные целые (count() — UInt64) строкой
        (output_format_json_quote_64bit_integers=1 по умолчанию). Хелпер сверки приводит числовые
        строки к int, остальные значения не меняет."""
        mod = _load_scenario(self.fake)
        self.assertEqual(mod._scalar_value("3000"), 3000)
        self.assertEqual(mod._scalar_value(2), 2)
        self.assertIsNone(mod._scalar_value(None))
        self.assertEqual(mod._scalar_value("7c"), "7c", "нечисловая строка не должна превращаться в число")

    def test_dbt_debug_check_accepts_real_run6_output_and_rejects_failures(self):
        """Живой run6 на A2: `dbt debug` вернул код 0 и `Connection test: [OK connection ok]` с ANSI-цветами,
        а сверка сценария требовала ровно `[OK]` — падал только регексп, подключение было рабочим.
        Хелпер снимает ANSI, требует маркер проверки подключения и отвергает ошибки в других проверках."""
        mod = _load_scenario(self.fake)
        ok = ("12:00:00  Running with dbt=1.8.4\n"
              "12:00:00  Required dependencies: - git \x1b[32m[OK found]\x1b[0m\n"
              "12:00:00  Connection test: [\x1b[32mOK connection ok\x1b[0m]\n"
              "12:00:00  All checks passed!\n")
        self.assertTrue(mod._dbt_connection_ok(ok), "фактический успешный вывод run6 отвергнут")
        # нет маркера проверки подключения — мало `OK` от проверки зависимостей
        self.assertFalse(mod._dbt_connection_ok("Required dependencies: - git \x1b[32m[OK found]\x1b[0m\n"))
        self.assertFalse(mod._dbt_connection_ok(""))
        # провал других проверок при уже напечатанном Connection test — не успех
        self.assertFalse(mod._dbt_connection_ok(ok.replace("[OK found]", "\x1b[31m[ERROR]\x1b[0m")))
        self.assertFalse(mod._dbt_connection_ok(ok.replace("OK connection ok", "ERROR connection failed")))

    def test_destroy_failure_is_reported_not_swallowed(self):
        os.environ["DESTROY_RC"] = "3"
        try:
            out, stdout = self._run_failing_scenario()
        finally:
            os.environ.pop("DESTROY_RC", None)
        # отказ destroy — отдельная ошибка cleanup (в цепочке исключений исходная сохраняется pytest'ом)
        self.assertIn("cleanup: destroy вернул 3", out)
        self.assertTrue(Path(os.environ["B2_KEEP_DIR"], "state").exists(), "state не сохранён при отказе destroy")
        # диагностика собрана и напечатана ДО отказа destroy — причина не теряется вместе с cleanup
        self.assertIn("password authentication failed", stdout)
        self.assertNotIn("pg-secret-7f3a", stdout)

    def test_no_state_after_init_failure_moves_without_destroy(self):
        # init не создал secret.env (упал) — destroy не вызывается, каталог сохранён в keep
        mod = _load_scenario(self.fake)
        (mod.RUNTIME / "lab.sh").write_text(FAKE_LAB_SH.replace('init) mkdir -p "$STATE";', 'init) echo "init failed" >&2; exit 1 ;;\n  init-b) mkdir -p "$STATE";'))
        with self.assertRaises(AssertionError) as cm:
            mod.test_runtime_scenario_on_vm()
        self.assertIn("lab.sh ('init',): код 1", str(cm.exception))
        self.assertFalse((self.fake / "calls").exists(), "destroy/диагностика не должны были вызываться")
        self.assertTrue(Path(os.environ["B2_KEEP_DIR"]).exists(), "keep не создан")


if __name__ == "__main__":
    unittest.main()
