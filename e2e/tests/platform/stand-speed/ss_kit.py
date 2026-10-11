"""Сессия отладки и параллельный pytest стенда A2 (`stand.sh up | test | down`, `run --workers`): помощники приёмки.

Проверяемая система — команда стенда из `E2E_REPO` и облако A2 (только чтение, `lib.a2api`). Ветки проектов, в
которые тест добавляет коммиты, — локальные клоны во временном каталоге теста: рабочие деревья разработчика не
трогаются. Пробники `probes/` гоняются стендом из ветки тестов этой задачи (`E2E_TESTS_BRANCH`).
"""

import hashlib
import sys
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from lib.a2api import A2
from lib.sh import log, run, step
from st_kit import Guard, StandRun, e2e_repo, repos_env

HERE = Path(__file__).parent
PROBES = "tests/platform/stand-speed/probes"
TESTS_BRANCH = os.environ.get("E2E_TESTS_BRANCH", "test/stand-speed")
PROBE_FILES = ["--", "-o", "python_files=probe_*.py"]   # каталог пробников: pytest собирает probe_*.py


def session_prefix(task: str) -> str:
    """Имя ВМ сессии — `e2e-<задача>-s-<время>` (R2)."""
    return f"e2e-{task}-s-"


def session_dir(task: str) -> Path:
    """Локальный каталог сессии вне git (R2): `runs/<задача>/session/` дерева стенда."""
    return e2e_repo() / "runs" / task / "session"


def known_hosts_digest() -> str:
    p = Path.home() / ".ssh" / "known_hosts"
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "нет файла"


# ---------- клоны проектов: ветки с коммитами теста

def git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=stand-speed", "-c", "user.email=e2e@neral.invalid",
                        *args], capture_output=True, text=True)
    assert r.returncode == 0, f"git {' '.join(args)} в {repo}: {r.stderr[-1000:]}"
    return r.stdout.strip()


def clone(src: str | Path, dst: Path, branch: str) -> Path:
    """Локальный клон `main` проекта с веткой `branch` от него; `main` клона — тот же SHA, что у источника."""
    r = subprocess.run(["git", "clone", "-q", "--local", "--branch", "main", str(src), str(dst)],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"клон {src}: {r.stderr[-1000:]}"
    git(dst, "switch", "-q", "-c", branch)
    return dst


def commit(repo: Path, path: str, line: str) -> str:
    """Коммит: строка дописана в файл `path` (файл создаётся при отсутствии); возвращает полный SHA."""
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", f"stand-speed: пробная правка {path}")
    return git(repo, "rev-parse", "HEAD")


# ---------- итоги прогона и круга

def stand_log(out: Path) -> str:
    p = out / "stand.log"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def steps(out: Path) -> list[tuple[str, str, str, str]]:
    """Строки `== <время> <шаг> start|end|skip [код]` → (время, шаг, событие, код)."""
    rows = []
    for line in stand_log(out).splitlines():
        p = line.split()
        if len(p) >= 4 and p[0] == "==" and p[3] in ("start", "end", "skip"):
            rows.append((p[1], p[2], p[3], p[4] if len(p) > 4 else ""))
    return rows


def step_times(out: Path) -> dict[str, dict[str, str]]:
    t: dict[str, dict[str, str]] = {}
    for when, name, event, code in steps(out):
        t.setdefault(name, {})[event] = when
        if event == "end":
            t[name]["code"] = code
    return t


def iso_s(ts: str) -> float:
    return time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))


def codes(out: Path) -> dict[str, str]:
    p = out / "codes"
    return dict(x.split("=", 1) for x in p.read_text().split() if "=" in x) if p.exists() else {}


def shas(out: Path) -> dict[tuple[str, str], str]:
    res = {}
    for line in (out / "shas").read_text().splitlines():
        repo, branch, sha = line.split()
        res[(repo, branch)] = sha
    return res


def session_lines(out: Path) -> list[tuple[str, int]]:
    """Строки `session <имя ВМ> круг <n>` (R6)."""
    return [(m.group(1), int(m.group(2)))
            for m in re.finditer(r"session (\S+) круг (\d+)", stand_log(out))]


def bundles(out: Path, repo: str) -> list[str]:
    """Доставка ветки в `stand.log` (R3): `bundle <репо> <старый>..<новый>` или `bundle <репо> full <новый>`."""
    return re.findall(rf"^bundle {re.escape(repo)} (\S+(?: \S+)?)\s*$", stand_log(out), flags=re.M)


def junit_cases(path: Path) -> list[dict]:
    """Тесты `junit-xml`: класс, имя, исход и свойства (`record_property`)."""
    root = ET.parse(path).getroot()
    cases = []
    for tc in root.iter("testcase"):
        outcome = "passed"
        for tag in ("failure", "error", "skipped"):
            if tc.find(tag) is not None:
                outcome = tag
        props = {p.get("name"): p.get("value") for p in tc.iter("property")}
        cases.append({"id": (tc.get("classname", ""), tc.get("name", "")), "outcome": outcome, "props": props})
    return cases


# ---------- облако

@contextmanager
def guarded(a2: A2):
    """Сверка облака вокруг теста или модуля, как `st_kit.clean_cloud`: своих ВМ после нет; адресов — как до, если
    чужих ВМ не было."""
    g = Guard(a2)
    foreign_before = bool(a2.servers())
    before = a2.floating_ips_used()
    with g.watch:
        yield g
    step("сверка облака: ВМ задач теста нет; публичных адресов — как до (%d)", before)
    deadline = time.monotonic() + 300
    while g.own_vms() and time.monotonic() < deadline:
        time.sleep(10)
    left = [s["name"] for s in g.own_vms()]
    assert not left, f"после теста остались ВМ {left} — `stand.sh down`/`reap`"
    if foreign_before or any(not g.mine(s) for s in g.watch.seen.values()) or bool(a2.servers()):
        log.info("  в проекте были чужие ВМ — счётчик адресов общий на проект, не сверяется")
    else:
        assert a2.floating_ips_used() == before, "после теста публичных адресов больше, чем до"


def session_vms(a2: A2, task: str) -> list[dict]:
    return [s for s in a2.servers() if str(s.get("name", "")).startswith(session_prefix(task))]


# ---------- команды стенда

class Stand:
    """Команды стенда одной задачи с окружением теста (пути клонов вместо рабочих деревьев разработчика)."""

    def __init__(self, stand: Path, task: str, env: dict | None = None):
        self.stand, self.task = stand, task
        self.env = {**repos_env(), **(env or {})}
        self.texts: list[str] = []                    # вывод всех команд — для проверки утечек (A13)

    def start(self, cmd: str, out: Path | None, *args: str) -> StandRun:
        a = [cmd, "--task", self.task, *args]
        if out is not None:
            out.mkdir(parents=True, exist_ok=True)
            a[3:3] = ["--out", str(out)]               # --out — до `--` с аргументами pytest
        return StandRun(self.stand, a, out or Path("."), env=self.env)

    def call(self, cmd: str, out: Path | None, *args: str, timeout: float = 3600) -> tuple[int, str, float]:
        """Команда до конца: код, вывод, секунды от запуска до кода."""
        t0 = time.monotonic()
        r = self.start(cmd, out, *args)
        code = r.wait(timeout=timeout)
        self.texts.append(r.text)
        return code, r.text, time.monotonic() - t0

    def plain(self, *args: str, timeout: float = 900):
        """`status`, `reap` и команды без `--task`."""
        r = run(["bash", str(self.stand), *args], env=self.env, timeout=timeout, check=False)
        self.texts.append(r.text)
        return r


def probe(name: str) -> list[str]:
    """`--task-tests` пробника этой задачи; каталог пробников — с отбором `probe_*.py`."""
    path = f"{PROBES}/{name}"
    return ["--task-tests", path, *(PROBE_FILES if not name.endswith(".py") else [])]


class ForeignVM:
    """ВМ проекта с именем не `e2e-…` (A8): создаётся и удаляется командой стенда `a2.py create`/`delete` (контракт
    `create <state> <name> <ttl_min> <flavor>`), с отдельным каталогом состояния."""

    def __init__(self, a2: A2, state: Path):
        self.a2, self.state = a2, state
        self.name = f"keep-stand-speed-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
        self.t0 = 0.0

    def _a2py(self, *args: str) -> int:
        a2py = e2e_repo() / "stand" / "a2" / "a2.py"
        return subprocess.run([sys.executable, "-I", str(a2py), *args], env={**os.environ, **repos_env()},
                              timeout=900, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode

    def create(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        assert self._a2py("create", str(self.state), self.name, "120", "m1.medium") == 0, "чужая ВМ не создана"
        self.t0 = time.monotonic()

    def alive(self) -> bool:
        return any(s.get("name") == self.name for s in self.a2.servers())

    def delete(self):
        if (self.state / "id").exists():
            self._a2py("delete", str(self.state))
        assert not self.alive(), f"ВМ {self.name} не удалена — удалить вручную"
