"""Фикстуры приёмки e03-isolation: помощники — `e03_kit.py`, `iso01.py` (каталог с дефисом — не пакет).

Cloud-тесты (маркер `cloud`) работают только при явном opt-in (`E03_ALLOW_CLOUD=1`) и только на lab-ctl:
иначе фикстура `cloud_cfg` падает **до** какого-либо API-вызова с перечнем невыполненных предусловий
(имена ключей, без значений). Безопасные тесты логики (`test_safe.py`, `test_iso01_logic.py`) фикстуру
не используют и запускаются где угодно.

Единый результат: `report` — **session**-фикстура, один `Report` на прогон; текст и summary (обезличены)
сохраняются в state (`e03-run.json`) и печатаются в конце. `final_status` делает pytest красным при любом
обязательном не-PASS, а также при ошибках создания/очистки (`run_errors`) — только явно перенесённые цели
(Gitea #12, длительное наблюдение — блок 3) не влияют на исход.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import e03_kit as kit  # noqa: E402
import iso01  # noqa: E402

# --- блокировка внешних вызовов по умолчанию: safe-тесты (без маркеров cloud/outside) не могут запустить реальный
# `yc`/`ssh`/`scp`/`rsync` или соединиться с не-loopback адресом, даже если fake-слой снят раньше времени (defect
# изоляции double, 6dba2ed: teardown фикстуры после снятия monkeypatch уходил в реальный yc). Легитимные вызовы —
# `sys.executable -c <гостевой скрипт>` и loopback (127.0.0.1/::1) для локальных listener'ов.
BLOCKED_BINARIES = ("yc", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "socat", "curl", "wget")
LOOPBACK = ("127.", "::1", "localhost")


def _bin(cmd) -> str:
    try:
        return Path(str(cmd[0])).name
    except (IndexError, TypeError):
        return ""


def _is_loopback(host) -> bool:
    h = str(host[0] if isinstance(host, (tuple, list)) else host)
    return h.startswith(LOOPBACK) or h in LOOPBACK


@pytest.fixture(autouse=True)
def _block_external_by_default(request, monkeypatch):
    """Autouse для всех тестов каталога, кроме маркированных `cloud`/`outside` (им внешние вызовы разрешены
    только после preflight/opt-in). Подмена — на уровне модулей, чтобы fake-слои тестов не могли её обойти."""
    if request.node.get_closest_marker("cloud") or request.node.get_closest_marker("outside"):
        yield
        return
    real_run, real_popen, real_cc = subprocess.run, subprocess.Popen, __import__("socket").create_connection

    def run(cmd, *a, **kw):
        if _bin(cmd) in BLOCKED_BINARIES:
            raise AssertionError(f"safe-тест: запуск внешней программы заблокирован ({_bin(cmd)})")
        return real_run(cmd, *a, **kw)

    def popen(cmd, *a, **kw):
        if _bin(cmd) in BLOCKED_BINARIES:
            raise AssertionError(f"safe-тест: запуск внешней программы заблокирован ({_bin(cmd)})")
        return real_popen(cmd, *a, **kw)

    def cc(address, *a, **kw):
        if not _is_loopback(address):
            raise AssertionError(f"safe-тест: соединение с не-loopback адресом заблокировано")
        return real_cc(address, *a, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    import socket
    monkeypatch.setattr(socket, "create_connection", cc)
    # реальный runner A3 (`yc_vm.run` → subprocess yc) — тоже заблокирован, даже если модуль уже загружен в kit
    m = kit._yc_vm
    if m is not None and hasattr(m, "run"):
        monkeypatch.setattr(m, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("safe-тест: реальный yc_vm.run заблокирован")))
    yield


@pytest.fixture(scope="session")
def cloud_cfg():
    problems = kit.preflight(dict(os.environ))
    if problems:
        pytest.fail("предусловия cloud-блока E03 не выполнены, облако не трогаю:\n  - " + "\n  - ".join(problems))
    return kit.load_config(dict(os.environ))


@pytest.fixture(scope="session")
def report(cloud_cfg):
    """Один отчёт на прогон: session-scope — teardown `vms` добавляет в него остатки/ошибки очистки."""
    r = kit.Report(cloud_cfg.secrets())
    yield r
    # финальный статус — после teardown `vms` (session-фикстуры завершаются в порядке зависимостей: vms → report → cloud_cfg)
    final = r.final_status()
    txt = r.text()
    print("\n=== E03 report ===\n" + txt + f"\n=== E03 final: {final} ===")
    try:
        kit.save_run(cloud_cfg.state_dir, report=r.summary(), final_status=final)
    except OSError as e:
        pytest.fail(f"E03: отчёт не сохранён в state ({type(e).__name__})", pytrace=False)
    if final != "PASS":
        pytest.fail(f"E03: итог прогона {final} — есть непрошедшие/недоказанные проверки (см. отчёт выше и state e03-run.json)", pytrace=False)
