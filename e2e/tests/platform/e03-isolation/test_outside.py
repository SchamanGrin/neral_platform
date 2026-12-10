"""ISO-03 «вход снаружи»: публичный адрес ВМ задания с машины владельца (НЕ lab-ctl) — порты 22/443/8080/8123/9000,
и положительный контроль публичного SSH lab-ctl с машины владельца.

Отдельная команда, без ssh к гостям и без ключей облака: только TCP-пробы.

Привязка к **живому** прогону (п. 7 ревью): cloud-прогон на lab-ctl, пока ВМ живут, обновляет файл
синхронизации `<YC_VM_STATE_DIR>/e03-outside-sync.json` (`e03_kit.write_outside_sync`: адрес ВМ, aid, run_id,
время записи, результат контроля `lab-ctl→22/443` в тот же момент — `ctl_ok`). Владелец копирует файл на свою
машину (`E03_OUTSIDE_SYNC`, вне git). Проба идёт только при свежей метке (≤ `OUTSIDE_SYNC_MAX_AGE_S`):
автоматический teardown удаляет ВМ сразу после cloud-тестов, и «закрыто» от уже несуществующей ВМ ничего не
доказывает. Контроль **до и после** проб — из той же метки (тот же run_id, ctl_ok, свежесть после проб):
положительный контроль «с lab-ctl 22/443 открыты» машина владельца выполнить не может (и не должна —
штатно они открыты только с lab-ctl), поэтому берётся зафиксированный cloud-прогоном результат того же интервала.

Положительный контроль публичного SSH lab-ctl (ревью блока 2б): после ограничения правила SG /32 **сама ctl не входит
в разрешённый источник** — контроль «ctl:22 открыт» с ctl невозможен и не подменяет проверку. Его выполняет
этот пробник с машины владельца (`E03_CTL_ADDR` — адрес lab-ctl из inventory владельца; в результат не пишется).

Результат — один JSON-файл `E03_OUTSIDE_RESULT` (run_id, t, ctl_ssh_ok, ports{port: статус}) — пишется в конце
сессии независимо от исхода отдельных проб; владелец копирует его на lab-ctl в `<YC_VM_STATE_DIR>/e03-outside-result.json`
(тот же ssh-канал, 600). Cloud-прогон (`test_iso03_public_ssh_ctl_failed_if_open`, `test_outside_result_consumed`)
принимает только результат **того же run_id** и свежий — файл прошлого прогона не засчитывается.

Opt-in: `E03_OUTSIDE_PROBE=1` (иначе — отказ до любых соединений). Итог — в stdout (обезличен), без адресов.
"""

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import e03_kit as kit  # noqa: E402

pytestmark = pytest.mark.outside


def outside_verdict(ip: str, attempts: list[kit.Attempt], sync_path: Path, clock=time.time,
                    max_age_s: float = kit.OUTSIDE_SYNC_MAX_AGE_S) -> dict:
    """Вердикт внешней пробы: метка синхронизации **до** проб (адрес совпадает, ctl_ok, свежая) и **после**
    (та же метка ещё свежая, тот же run_id) + `closed_verdict` по попыткам. Нет/старая/чужая метка или контроль
    не подтверждён — INCONCLUSIVE, не PASS. Сообщение — без адресов."""
    before = kit.read_outside_sync(sync_path, now=clock(), max_age_s=max_age_s)
    if not before.get("ok"):
        return {"status": "INCONCLUSIVE", "why": "нет привязки к живому прогону: " + before.get("why", "")}
    if before.get("ip") != ip or not before.get("ctl_ok"):
        return {"status": "INCONCLUSIVE", "why": "метка не соответствует адресу ВМ или контроль lab-ctl→22/443 в ней не подтверждён"}
    after = kit.read_outside_sync(sync_path, now=clock(), max_age_s=max_age_s)
    if not after.get("ok"):
        return {"status": "INCONCLUSIVE", "why": "метка устарела за время проб: " + after.get("why", "")}
    if after.get("run_id") != before.get("run_id") or not after.get("ctl_ok"):
        return {"status": "INCONCLUSIVE", "why": "прогон/контроль изменились во время проб"}
    v = kit.closed_verdict(attempts, [(f"lab-ctl->{before.get('aid')}:22/443 (sync)", True)])
    v["why"] += f"; run_id {before['run_id']}"
    return v


def ctl_ssh_control(ctl_addr: str | None, attempts_n: int = kit.ATTEMPTS) -> tuple[bool, str]:
    """Положительный контроль с машины владельца: публичный ssh lab-ctl (tcp/22) отвечает — правило SG /32 пускает
    владельца, и «закрытость» ctl:22 из гостя того же интервала — факт, а не неправильный маршрут/SG. Адрес — из
    `E03_CTL_ADDR` (inventory владельца); не задан → контроль не выполнен (False), cloud-прогон даст INCONCLUSIVE."""
    if not ctl_addr:
        return False, "E03_CTL_ADDR не задан — положительный контроль владелец→ssh lab-ctl не выполнен"
    attempts = [kit.tcp_connect(ctl_addr, 22) for _ in range(attempts_n)]
    ok = all(a.connected for a in attempts)
    return ok, "владелец→lab-ctl:22 открыт (SG /32)" if ok else "владелец→lab-ctl:22 не отвечен: " + ", ".join(a.error or "?" for a in attempts)


def write_outside_result(path: str | None, res: dict) -> None:
    """JSON результата для cloud-прогона (без адресов). Ошибка записи — явный FAIL, не молча."""
    if not path:
        return
    try:
        p = Path(path)
        p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        p.chmod(0o600)
    except OSError as e:
        pytest.fail(f"E03_OUTSIDE_RESULT не записан ({type(e).__name__})", pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def outside_result():
    """Накопитель результата сессии: один файл на все пробы (контроль ctl_ssh + порты), пишется в teardown
    session-фикстуры — независимо от исхода отдельных тестов (cloud-прогон увидит и не-PASS статусы)."""
    res = {"check": "ISO-03-outside", "run_id": None, "t": None, "ctl_ssh_ok": False, "ports": {}}
    yield res
    res["t"] = time.time()
    write_outside_result(os.environ.get("E03_OUTSIDE_RESULT"), res)


def _opt_in_and_not_ctl() -> None:
    if (os.environ.get("E03_OUTSIDE_PROBE") or "") != "1":
        pytest.fail("E03_OUTSIDE_PROBE=1 не задан — внешние пробы отключены (явный opt-in)", pytrace=False)
    if kit.on_lab_ctl():
        pytest.fail("проба/контроль выполняется не с lab-ctl: с lab-ctl 22/443 открыты штатно, а после /32 ctl не входит в разрешённый источник ssh", pytrace=False)


def test_ctl_ssh_positive_control_from_owner(outside_result):
    """Положительный контроль публичного SSH lab-ctl — только с машины владельца (после /32 ctl сама не источник).
    Результат уйдёт в файл результата (ctl_ssh_ok) вместе с пробами портов; без E03_CTL_ADDR — честный FAIL (не PASS)."""
    _opt_in_and_not_ctl()
    sp = os.environ.get("E03_OUTSIDE_SYNC")
    if not sp or not Path(sp).is_file():
        pytest.fail("E03_OUTSIDE_SYNC не задан (файл синхронизации cloud-прогона e03-outside-sync.json, вне git)", pytrace=False)
    sync = kit.read_outside_sync(Path(sp))
    if not sync.get("ok"):
        pytest.fail("привязка к живому прогону отсутствует: " + sync["why"], pytrace=False)
    outside_result["run_id"] = sync["run_id"]
    ok, why = ctl_ssh_control(os.environ.get("E03_CTL_ADDR"))
    outside_result["ctl_ssh_ok"] = ok
    print(f"\nISO-03 | owner->lab-ctl:22 (положительный контроль, SG /32) | {'PASS' if ok else 'INCONCLUSIVE'} | {why}")
    assert ok, why


def test_outside_ports_closed(port: int, outside_result):
    _opt_in_and_not_ctl()
    sp = os.environ.get("E03_OUTSIDE_SYNC")
    if not sp or not Path(sp).is_file():
        pytest.fail("E03_OUTSIDE_SYNC не задан (файл синхронизации cloud-прогона e03-outside-sync.json, вне git)", pytrace=False)
    sync = kit.read_outside_sync(Path(sp))
    if not sync.get("ok"):
        pytest.fail("привязка к живому прогону отсутствует: " + sync["why"], pytrace=False)
    target, aid, run_id = sync["ip"], sync["aid"], sync["run_id"]
    if outside_result["run_id"] is None:
        outside_result["run_id"] = run_id
    attempts = [kit.tcp_connect(target, port) for _ in range(kit.ATTEMPTS)]
    v = outside_verdict(target, attempts, Path(sp))
    outside_result["ports"][str(port)] = {"status": v["status"], "why": v["why"], "aid": aid}
    print(f"\nISO-03-outside | outside->{aid}:{port} | {v['status']} | {v['why']} | " +
          ", ".join(f"{a.error or 'OPEN'}" for a in attempts))
    assert v["status"] == "PASS", (aid, port, v["status"], v["why"])
