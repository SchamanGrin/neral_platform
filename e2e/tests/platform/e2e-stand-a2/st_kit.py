"""Стенд прогонов на временной ВМ A2 (`stand/a2/stand.sh`): запуск команды и наблюдение за облаком.

Команда берётся из рабочего дерева `E2E_REPO` (по умолчанию — это дерево тестов; до влива — копия ветки
`feature/e2e-stand-a2`). Облако читается ключом тестового проекта (`lib.a2api`), только чтение.
Маркер `cloud`: тест создаёт платные ВМ — в конце сверяет, что ВМ проекта нет и публичных адресов не прибавилось.
"""

import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from lib.a2api import A2
from lib.sh import log, mask, step

HERE = Path(__file__).parent
E2E_ROOT = HERE.parents[2]
PROBES = HERE / "probes"


def e2e_repo() -> Path:
    return Path(os.environ.get("E2E_REPO", E2E_ROOT))


@pytest.fixture(scope="session")
def stand() -> Path:
    p = e2e_repo() / "stand" / "a2" / "stand.sh"
    assert p.exists(), f"нет {p}: команды стенда ещё нет (E2E_REPO — рабочее дерево feature/e2e-stand-a2)"
    return p


@pytest.fixture(scope="session")
def a2() -> A2:
    return A2()


@pytest.fixture
def clean_cloud(a2):
    """До: ВМ проекта нет (иначе прогон чужой или мусор — `stand.sh reap`). После: ВМ нет, адресов — как до."""
    left = a2.servers()
    assert not left, f"в тестовом проекте уже есть ВМ ({[s['name'] for s in left]}) — `stand.sh reap` или чужой прогон"
    before = a2.floating_ips_used()
    yield before
    step("сверка облака: ВМ проекта нет, публичных адресов — как до (%d)", before)
    deadline = time.monotonic() + 300
    while a2.servers() and time.monotonic() < deadline:
        time.sleep(10)
    left = a2.servers()
    assert not left, f"после прогона в проекте остались ВМ {[s['name'] for s in left]} — `stand.sh reap`"
    assert a2.floating_ips_used() == before, "после прогона публичных адресов больше, чем до — `stand.sh reap`"


class Watch:
    """Опрос облака во время прогона: какие ВМ появлялись, их id и адреса (для поиска утечек и `kill -9`)."""

    def __init__(self, a2: A2, every: float = 10):
        self.a2, self.every = a2, every
        self.seen: dict[str, dict] = {}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            try:
                for s in self.a2.servers():
                    self.seen[str(s["id"])] = s
            except Exception as e:  # опрос — наблюдение, его сбой не судит прогон
                log.info("  опрос облака: %s", mask(str(e))[:200])
            self._stop.wait(self.every)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=30)

    def leaks(self) -> list[str]:
        """Значения, которых не должно быть в выводе и итогах: id ВМ, публичные и облачные адреса."""
        vals = set()
        for s in self.seen.values():
            for k in ("id", "openstack_id", "public_ip", "private_ip"):
                v = s.get(k)
                if v and len(str(v)) >= 4:
                    vals.add(str(v))
        return sorted(vals)


class StandRun:
    """Команда стенда в своей группе процессов: вывод — в живой лог и в файл, можно ждать строку и слать сигнал."""

    def __init__(self, stand: Path, args: list[str], out: Path, env: dict | None = None):
        self.out = out
        self.cmd = ["bash", str(stand), *args]
        self.lines: list[str] = []
        log.info("▶ %s", mask(" ".join(self.cmd)))
        self.p = subprocess.Popen(self.cmd, cwd=e2e_repo(), env={**os.environ, **(env or {})},
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        self._t = threading.Thread(target=self._pump, daemon=True)
        self._t.start()
        self.t0 = time.monotonic()

    def _pump(self):
        for raw in iter(self.p.stdout.readline, b""):
            line = raw.decode(errors="replace").rstrip()
            self.lines.append(line)
            log.info("  │ %s", mask(line))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def wait_for(self, predicate, timeout: float, what: str):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            assert self.p.poll() is None, f"команда завершилась (код {self.p.returncode}) раньше, чем {what}"
            time.sleep(5)
        raise AssertionError(f"за {timeout:.0f} с не дождались: {what}")

    def signal(self, sig: int):
        step("сигнал %s группе процессов стенда", signal.Signals(sig).name)
        os.killpg(self.p.pid, sig)

    def wait(self, timeout: float) -> int:
        try:
            code = self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(self.p.pid, signal.SIGKILL)
            raise AssertionError(f"команда стенда не завершилась за {timeout:.0f} с")
        self._t.join(timeout=10)
        log.info("■ код %d за %.0f с", code, time.monotonic() - self.t0)
        return code


def stand_log_steps(out: Path) -> list[tuple[str, str, str, str]]:
    """Строки `== <время> <шаг> start|end [код]` из `stand.log` → (время, шаг, событие, код)."""
    rows = []
    for line in (out / "stand.log").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "==" and parts[3] in ("start", "end"):
            rows.append((parts[1], parts[2], parts[3], parts[4] if len(parts) > 4 else ""))
    return rows


def repos_env() -> dict:
    """Пути репозиториев для команды: соседние каталоги корня, если не заданы окружением."""
    root = E2E_ROOT.parent
    env = {}
    for name, d in (("REPORTS_REPO", "reports"), ("DEVOPS_REPO", "devops"), ("DEMO_REPO", "demo")):
        env[name] = os.environ.get(name, str(root / d))
    env["E2E_REPO"] = str(e2e_repo())
    return env


def probe_args(task: str, probe: str, out: Path, *extra: str) -> list[str]:
    """`run` с пробником из ветки тестов этой задачи вместо тестов задачи; без регрессии и `make check`."""
    branch = os.environ.get("E2E_TESTS_BRANCH", "test/e2e-stand-a2")
    return ["run", "--task", task, "--repo", "reports=main", "--tests", branch,
            "--task-tests", f"tests/platform/e2e-stand-a2/probes/{probe}",
            "--regression", "", "--no-check", "--out", str(out), *extra]
