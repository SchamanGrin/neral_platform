"""Пробник stand-speed (A2, A5): зелёный тест на 1 мин — тесты задачи круга `reports`. Не `test_*`."""

import time

from lib.sh import step


def test_probe_minute():
    for i in range(6):
        step("пробник: %d с из 60", i * 10)
        time.sleep(10)
