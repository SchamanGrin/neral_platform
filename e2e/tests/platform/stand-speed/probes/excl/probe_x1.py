"""Пробник stand-speed (A11): монопольный тест — первым в модуле: без второго прохода он стартует раньше прочих.
Не `test_*` — pytest сам его не собирает."""

import os
import time

import pytest

from lib.sh import step


def _work(record_property, name, seconds):
    t0 = time.time()
    step("пробник x1 %s: старт", name)
    time.sleep(seconds)
    record_property("worker", os.environ.get("PYTEST_XDIST_WORKER", "none"))
    record_property("t0", f"{t0:.1f}")
    record_property("t1", f"{time.time():.1f}")


@pytest.mark.exclusive
def test_probe_exclusive(record_property):
    _work(record_property, "exclusive", 5)


def test_probe_a(record_property):
    _work(record_property, "a", 20)


def test_probe_b(record_property):
    _work(record_property, "b", 20)
