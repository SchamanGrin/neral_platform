"""Пробник stand-speed (A11): параллельная нагрузка второго модуля. Не `test_*`."""

import os
import time

from lib.sh import step


def _work(record_property, name):
    t0 = time.time()
    step("пробник x2 %s: старт", name)
    time.sleep(20)
    record_property("worker", os.environ.get("PYTEST_XDIST_WORKER", "none"))
    record_property("t0", f"{t0:.1f}")
    record_property("t1", f"{time.time():.1f}")


def test_probe_a(record_property):
    _work(record_property, "a")


def test_probe_b(record_property):
    _work(record_property, "b")
