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


def vm_prefix(task: str) -> str:
    """Имя ВМ прогона — `e2e-<задача>-<время>` (R2): по префиксу тест узнаёт свои ВМ среди чужих."""
    return f"e2e-{task}-"


class Guard:
    """Сверка облака вокруг теста: свои ВМ (по имени задачи) удалены; адреса сверяются, если чужих ВМ не было."""

    def __init__(self, a2: A2):
        self.a2, self.tasks = a2, []
        self.watch = Watch(a2)

    def own(self, task: str) -> str:
        """Регистрирует задачу прогона; своих ВМ до старта быть не должно (остаток прошлого прогона — `reap`)."""
        left = [s["name"] for s in self.a2.servers() if str(s.get("name", "")).startswith(vm_prefix(task))]
        assert not left, f"ВМ прошлого прогона {left} — `stand.sh reap`"
        self.tasks.append(task)
        return task

    def mine(self, s: dict) -> bool:
        return any(str(s.get("name", "")).startswith(vm_prefix(t)) for t in self.tasks)

    def own_together(self) -> int:
        """Больше всего своих ВМ в одном снимке облака (чужие не в счёт)."""
        return max((sum(any(n.startswith(vm_prefix(t)) for t in self.tasks) for n in snap)
                    for snap in self.watch.snapshots), default=0)

    def own_vms(self) -> list[dict]:
        return [s for s in self.a2.servers() if self.mine(s)]


@pytest.fixture
def clean_cloud(a2):
    """До: адреса проекта и чужие ВМ. После: своих ВМ нет; адресов — как до, если чужих ВМ за тест не было."""
    g = Guard(a2)
    foreign_before = bool(a2.servers())
    before = a2.floating_ips_used()
    with g.watch:
        yield g
    step("сверка облака: ВМ прогона нет; публичных адресов — как до (%d)", before)
    deadline = time.monotonic() + 300
    while g.own_vms() and time.monotonic() < deadline:
        time.sleep(10)
    left = [s["name"] for s in g.own_vms()]
    assert not left, f"после прогона остались ВМ {left} — `stand.sh reap`"
    foreign = foreign_before or any(not g.mine(s) for s in g.watch.seen.values()) or bool(a2.servers())
    if foreign:
        log.info("  в проекте были чужие ВМ — счётчик адресов общий на проект, не сверяется")
    else:
        assert a2.floating_ips_used() == before, "после прогона публичных адресов больше, чем до — `stand.sh reap`"


class Watch:
    """Опрос облака во время прогона: какие ВМ появлялись, их id, имена и адреса (утечки, `kill -9`, параллельность)."""

    def __init__(self, a2: A2, every: float = 10):
        self.a2, self.every = a2, every
        self.seen: dict[str, dict] = {}
        self.max_together = 0                         # больше всего ВМ в проекте за один опрос
        self.snapshots: list[set[str]] = []           # имена ВМ проекта в каждом опросе
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            try:
                now = self.a2.servers()
                self.max_together = max(self.max_together, len(now))
                self.snapshots.append({str(s.get("name", "")) for s in now})
                for s in now:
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

    def ssh_pids(self) -> list[int]:
        """Процессы `ssh` в группе процессов стенда (кроме самого стенда) — для обрыва соединения (T13)."""
        r = subprocess.run(["pgrep", "-g", str(self.p.pid), "-x", "ssh"], capture_output=True, text=True)
        return [int(x) for x in r.stdout.split()]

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
    """Строки `== <время> <шаг> start|end|skip [код]` из `stand.log` → (время, шаг, событие, код)."""
    rows = []
    for line in (out / "stand.log").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "==" and parts[3] in ("start", "end", "skip"):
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


def probe_args(task: str, probe: str, out: Path, *extra: str, repo: str = "reports=main", check: bool = False) -> list[str]:
    """`run` с пробником из ветки тестов этой задачи вместо тестов задачи; без регрессии и (по умолчанию) `make check`."""
    branch = os.environ.get("E2E_TESTS_BRANCH", "test/e2e-stand-a2")
    return ["run", "--task", task, "--repo", repo, "--tests", branch,
            "--task-tests", f"tests/platform/e2e-stand-a2/probes/{probe}",
            "--regression", "", *([] if check else ["--no-check"]), "--out", str(out), *extra]
