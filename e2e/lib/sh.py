"""Запуск внешних команд: make, docker, ssh. Секреты из вывода маскируются перед логом и сообщениями об ошибках.

Ход прогона виден в терминале (живые логи pytest, `log_cli` в pyproject.toml): шаг теста — «── …» (`step`), каждая
команда — строкой «▶ …» со временем, вывод
долгих команд (make, сборка, скачивание, перенос образов) — построчно, молчащая команда — «… ещё выполняется»
раз в 30 с, в конце — код и длительность.
"""

import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("e2e")

_SECRETS: set[str] = set()
HEARTBEAT = 30  # с без вывода — строка «ещё выполняется»


def step(msg: str, *args) -> None:
    """Шаг теста в живом выводе прогона: что сейчас проверяется или готовится."""
    log.info("── " + msg, *args)


def register_secret(value: str) -> None:
    """Значение маскируется во всех сообщениях тестов."""
    if value and len(value) >= 6:
        _SECRETS.add(value)


def mask(text: str) -> str:
    for s in _SECRETS:
        text = text.replace(s, "***")
    return text


@dataclass
class Result:
    cmd: list[str]
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err

    def describe(self) -> str:
        tail = mask(self.text)[-4000:]
        return f"$ {' '.join(self.cmd)}\nкод {self.code}\n{tail}"


def _is_long(cmd: list[str]) -> bool:
    """Команды, чей вывод показывать построчно: они долгие, и без вывода прогон выглядит зависшим."""
    head = " ".join(cmd[:3])
    return (cmd[0] == "make" or head.startswith(("docker build", "docker pull", "docker compose up"))
            or (cmd[0] == "sh" and "docker save" in " ".join(cmd)))


def _short(cmd: list[str]) -> str:
    s = mask(" ".join(cmd))
    return s if len(s) <= 160 else s[:157] + "…"


def run(cmd, *, cwd: Path | None = None, env: dict | None = None, input: str | bytes | None = None,
        timeout: float = 900, check: bool = True, stream: bool | None = None) -> Result:
    cmd = [str(c) for c in cmd]
    stream = _is_long(cmd) if stream is None else stream
    full_env = {**os.environ, **(env or {})}
    t0 = time.monotonic()
    if stream:
        where = f" (в {cwd})" if cwd else ""
        log.info("▶ %s%s", _short(cmd), where)
    else:
        log.debug("▶ %s", _short(cmd))

    p = subprocess.Popen(cmd, cwd=cwd, env=full_env, stdin=subprocess.PIPE if input is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    chunks: dict[str, list[bytes]] = {"out": [], "err": []}
    last = [time.monotonic()]

    def pump(name: str, pipe) -> None:
        for raw in iter(pipe.readline, b""):
            chunks[name].append(raw)
            last[0] = time.monotonic()
            if stream:
                line = raw.decode(errors="replace").rstrip()
                if line:
                    log.info("  │ %s", mask(line))
        pipe.close()

    readers = [threading.Thread(target=pump, args=(n, s), daemon=True)
               for n, s in (("out", p.stdout), ("err", p.stderr))]
    for t in readers:
        t.start()
    if input is not None:
        p.stdin.write(input if isinstance(input, bytes) else input.encode())
        p.stdin.close()

    deadline = t0 + timeout
    while p.poll() is None:
        now = time.monotonic()
        if now > deadline:
            p.kill()
            p.wait()
            raise AssertionError(f"команда не завершилась за {timeout:.0f} с: {_short(cmd)}")
        if now - last[0] >= HEARTBEAT:
            log.info("  … ещё выполняется %.0f с: %s", now - t0, _short(cmd)[:80])
            last[0] = now
        time.sleep(0.5)
    for t in readers:
        t.join(timeout=10)

    r = Result(cmd, p.returncode, b"".join(chunks["out"]).decode(errors="replace"),
               b"".join(chunks["err"]).decode(errors="replace"))
    took = time.monotonic() - t0
    if stream or took >= HEARTBEAT:
        log.info("■ код %d за %.0f с: %s", r.code, took, _short(cmd)[:80])
    if check and r.code != 0:
        raise AssertionError("команда завершилась с ошибкой\n" + r.describe())
    return r
