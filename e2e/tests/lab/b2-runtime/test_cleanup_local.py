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

import importlib.util
import io
import os
import contextlib
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCENARIO = HERE / "test_b2_runtime.py"

# сценарий импортирует pytest только ради pytestmark — без установленного pytest подставляем заглушку
if "pytest" not in sys.modules:
    try:
        import pytest  # noqa: F401
    except ImportError:
        import types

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
# фейковый docker: compose ps -a / logs — ответы с секретами (как в реальных логах airflow-init: DSN с паролем)
echo "docker $*" >>"$FAKE_DIR/calls"
[[ $1 == compose ]] || exit 1
case "$*" in
  *" ps -a "*) printf 'table\nairflow-init\texited\tunhealthy\t1\npostgres\trunning\thealthy\t0\n' ;;
  *" logs "*) printf 'airflow-init  | psycopg2.OperationalError: connection to server at "postgres" failed: password authentication failed for user "airflow"\nairflow-init  | conn: postgresql+psycopg2://airflow:pg-secret-7f3a@postgres/airflow\npostgres       | 2026-12-04 FATAL: password authentication failed for user "airflow"\n' ;;
  *) exit 1 ;;
esac
"""


def _load_scenario(fake_dir: Path):
    """Модуль сценария с LAB_REPO на фейковый runtime (lab.sh есть — первое условие теста)."""
    runtime = fake_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "lab.sh").write_text(FAKE_LAB_SH)
    (runtime / "lab.sh").chmod(0o755)
    (runtime / "compose.yml").write_text("name: neral-lab\n")
    os.environ["LAB_REPO"] = str(runtime.parent)
    os.environ["PATH"] = f"{fake_dir}/bin" + os.pathsep + os.environ["PATH"]
    spec = importlib.util.spec_from_file_location("b2_scenario_under_test", SCENARIO)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LAB = runtime.parent
    mod.RUNTIME = runtime
    return mod


class CleanupLocalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="b2-cleanup-local-"))
        self.fake = self.tmp / "fake"
        (self.fake / "bin").mkdir(parents=True)
        docker = self.fake / "bin" / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.fake_dir = self.fake
        os.environ["FAKE_DIR"] = str(self.fake)
        os.environ["B2_KEEP_DIR"] = str(self.tmp / "keep")
        self._env0 = {k: os.environ.get(k) for k in ("PATH", "LAB_REPO", "B2_KEEP_DIR", "FAKE_DIR")}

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
        # порядок: диагностика (ps, logs) → destroy — все по старому state, затем каталог перенесён в keep
        self.assertEqual([c.split(" ")[1] if c.startswith("docker") else c for c in calls],
                         ["compose", "compose", "destroy: 0"])
        keep = Path(os.environ["B2_KEEP_DIR"])
        self.assertTrue((keep / "state" / "secret.env").exists(), "state не сохранён в keep")
        log = (keep / "lab.log").read_text()
        self.assertIn("$ diagnose compose ps: код 0", log)
        self.assertIn("$ diagnose compose logs: код 0", log)
        self.assertIn("airflow-init\texited\tunhealthy\t1", log)
        self.assertIn("password authentication failed", log, "диагностика логов не собрана")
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
