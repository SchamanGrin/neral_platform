"""Пробник стенда (T6, T7, T13): один тест, спит 15 мин — окно для прерывания. Не `test_*` — pytest сам его не собирает."""

import time


def test_probe_slow():
    for i in range(90):
        print(f"пробник: {i * 10} с из 900", flush=True)
        time.sleep(10)
