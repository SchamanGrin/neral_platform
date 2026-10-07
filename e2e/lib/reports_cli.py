"""Запуск CLI модуля отчётов как чёрного ящика: `report <команда> … --json`, окружение задаёт тест.

Путь к CLI — `REPORTS_CLI` (по умолчанию `$REPORTS_REPO/.venv/bin/report`, создаётся `make venv` репозитория).
Окружение процесса собирается с нуля: переменные `LLM_*` и DSN — только те, что передал тест.
"""

import json
import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


@dataclass
class CliResult:
    args: list[str]
    code: int
    out: str
    err: str

    @property
    def json(self) -> dict:
        try:
            return json.loads(self.out)
        except ValueError as e:
            raise AssertionError(f"stdout не JSON: {e}\n{self.describe()}") from None

    def describe(self) -> str:
        return f"$ report {' '.join(self.args)}\nкод {self.code}\nstdout: {self.out[-3000:]}\nstderr: {self.err[-3000:]}"


def cli_path() -> Path:
    v = os.environ.get("REPORTS_CLI")
    if v:
        return Path(v)
    repo = os.environ.get("REPORTS_REPO")
    if not repo:
        raise RuntimeError("не задано REPORTS_REPO: путь к рабочему дереву neral-reports")
    return Path(repo) / ".venv" / "bin" / "report"


def base_env(**extra) -> dict[str, str]:
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    env.update({k: str(v) for k, v in extra.items() if v is not None})
    return env


def run(args: list[str], env: dict[str, str], cwd: Path, timeout: int = 300) -> CliResult:
    exe = cli_path()
    if not exe.exists():
        raise AssertionError(f"нет CLI {exe}: модуль не установлен (`make venv` в neral-reports)")
    p = subprocess.run([str(exe), *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return CliResult(args, p.returncode, p.stdout, p.stderr)


def start(args: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen:
    exe = cli_path()
    if not exe.exists():
        raise AssertionError(f"нет CLI {exe}: модуль не установлен (`make venv` в neral-reports)")
    return subprocess.Popen([str(exe), *args], env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def interrupt(p: subprocess.Popen, timeout: int = 30) -> CliResult:
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=timeout)
    return CliResult(list(map(str, p.args[1:])), p.returncode, out, err)
