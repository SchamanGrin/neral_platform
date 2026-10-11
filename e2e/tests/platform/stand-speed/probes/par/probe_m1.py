"""Пробник stand-speed (A10): модуль 1 из 4, два теста по 30 с; время и воркер — в свойствах junit. Не `test_*`."""

import os
import time

from lib.sh import step


def _sleep30(record_property, name):
    t0 = time.time()
    step("пробник m1 %s: старт", name)
    time.sleep(30)
    step("пробник m1 %s: конец", name)
    record_property("module", "m1")
    record_property("worker", os.environ.get("PYTEST_XDIST_WORKER", "none"))
    record_property("t0", f"{t0:.1f}")
    record_property("t1", f"{time.time():.1f}")


def test_probe_a(record_property):
    _sleep30(record_property, "a")


def test_probe_b(record_property):
    _sleep30(record_property, "b")
