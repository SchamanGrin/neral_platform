"""Порты тестовых сервисов на хосте прогона: свой диапазон у каждого воркера pytest-xdist, вне эфемерных.

`bind(0)` даёт порт из эфемерного диапазона ядра (32768–60999), откуда же берутся исходящие соединения: между выбором
порта и его занятием сервисом его может взять соединение соседнего воркера (stand-speed R13, ресерч В5). Здесь порт —
из диапазона воркера (`PYTEST_XDIST_WORKER` gw<N>; без xdist — первый), по счётчику процесса и с проверкой занятости.
"""

import itertools
import os
import socket

BASE, SPAN = 21000, 400                     # 21000–31399: ниже эфемерных и вне портов площадок (18000–18999)
_next = itertools.count()


def _worker() -> int:
    w = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    return int(w[2:]) if w.startswith("gw") and w[2:].isdigit() else 0


def free_port() -> int:
    lo = BASE + (_worker() % 26) * SPAN
    for _ in range(SPAN):
        port = lo + next(_next) % SPAN
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"нет свободного порта в диапазоне воркера {lo}–{lo + SPAN - 1}")
