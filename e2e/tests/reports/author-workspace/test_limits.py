"""Срок черновиков, предел слепка на прогон, квота хранения инсталляции (A18, A29, A30, A38, A41, A42)."""

import re
import time

import httpx
import pytest

from aw_kit import AUTHOR_REPORT, Workspace, package_hash_of_host_run, wait_until
from lib.sh import step
from rs_kit import INSTALLATION

pytestmark = pytest.mark.local


def _ws(svc, tmp_path) -> Workspace:
    w = Workspace(svc, tmp_path)
    w.init()
    w.put_package()
    return w


def test_T19_draft_ttl(author_service, tmp_path):
    """A18 (R16): черновик старше `drafts_ttl_days` удаляется с прогонами и слепками, ссылка — 410;
    опубликованная версия не удаляется. Возраст задаётся сдвигом `created_at` версии в базе, уборка — после
    перезапуска исполнителя."""
    svc = author_service()
    svc.start()
    w = _ws(svc, tmp_path)
    assert w.draft().json["version"] == 1
    assert w.cli("publish", "--json").code == 0
    p = w.root / "methodology.md"
    p.write_text(p.read_text() + "\nЧерновик, который истечёт.\n")
    d2 = w.draft().json
    assert d2["version"] == 2
    step("состарить оба черновика на 31 день и перезапустить исполнитель")
    svc.db.sql("UPDATE reports.author_draft SET created_at = now() - interval '31 days'")
    for proc in list(svc.workers):
        svc.kill_worker(proc)
    svc.start_worker()
    base = f"{svc.url}/author/{INSTALLATION}/{AUTHOR_REPORT}"
    with svc.author_client() as c:
        wait_until(lambda: c.get(f"/v1/author/drafts/{d2['draft_id']}").status_code == 410, 90,
                   "410 на удалённый черновик", every=2)
        vs = c.get(f"/v1/author/reports/{AUTHOR_REPORT}/versions").json()
    nums = {v["version"]: v["status"] for v in vs}
    assert 2 not in nums and nums.get(1) == "published", f"версии после уборки: {nums}"
    left = svc.db.sql(f"SELECT count(*) FROM reports.run WHERE id::text = '{d2['run_id']}'")
    assert left == "0", "прогон удалённого черновика остался"
    assert httpx.get(base + "/v/2").status_code in (404, 410)
    assert package_hash_of_host_run(svc), "опубликованный отчёт не запускается после уборки"
    rows = svc.db.sql("SELECT action FROM reports.author_event WHERE version = 2").split()
    assert any("delete" in a or "expire" in a for a in rows), f"нет записи аудита удаления: {rows}"


def test_T31_snapshot_limit(author_service, tmp_path):
    """A29 (R33): `snapshot_max_bytes` меньше слепка → прогон `failed` `snapshot_too_large`, слепка нет, код 1;
    без предела — проходит, размер слепка виден в метрике."""
    svc = author_service()
    svc.start()
    w = _ws(svc, tmp_path)
    ok = w.draft().json
    m = httpx.get(svc.url + "/metrics").text
    assert re.search(r"^reports_snapshot_bytes", m, re.M), "нет метрики reports_snapshot_bytes"
    svc.stop()

    tight = author_service()
    tight.installation["limits"] = dict(tight.installation["limits"], snapshot_max_bytes=64)
    tight.start()
    w2 = Workspace(tight, tmp_path, name="ws-tight")
    w2.init()
    w2.put_package()
    snaps = int(tight.db.sql("SELECT count(*) FROM reports.snapshot"))
    r = w2.draft(ok=False)
    assert r.code == 1 and r.json["status"] == "failed", tight.masked(r.describe())
    assert "snapshot_too_large" in r.out and "витрин" in r.out, r.out
    assert int(tight.db.sql("SELECT count(*) FROM reports.snapshot")) == snaps, "слепок сверх предела сохранён"
    assert ok["status"] == "ready"


def test_T32_storage_quota(author_service, tmp_path):
    """A30 (R34): квота заполнена → `draft` 507 `storage_quota_exceeded`; опубликованный отчёт у хоста работает;
    метрика заполнения есть."""
    svc = author_service()
    svc.start()
    w = _ws(svc, tmp_path)
    w.draft()
    assert w.cli("publish", "--json").code == 0
    svc.stop()
    step("тот же сервис с квотой 1 байт: хранилище уже заполнено")
    svc.installation["limits"] = dict(svc.installation["limits"], storage_quota_bytes=1)
    svc.write_installation()
    svc.workers.clear()
    svc.start(sync=False)
    p = w.root / "methodology.md"
    p.write_text(p.read_text() + "\nНовая версия сверх квоты.\n")
    r = w.cli("draft", "--json")
    assert r.code == 2 and "storage_quota_exceeded" in r.out + r.err, svc.masked(r.describe())
    assert package_hash_of_host_run(svc), "опубликованный отчёт не запускается при заполненной квоте"
    assert re.search(r"^reports_storage_quota_ratio", httpx.get(svc.url + "/metrics").text, re.M), \
        "нет метрики reports_storage_quota_ratio"


def test_T43_cleanup_on_schedule(author_service, tmp_path):
    """A38 (R16): уборка идёт по расписанию `drafts_cleanup_interval_s` без перезапуска исполнителя."""
    svc = author_service()
    svc.installation["drafts_cleanup_interval_s"] = 2
    svc.start()
    w = _ws(svc, tmp_path)
    d = w.draft().json
    pids = [p.pid for p in svc.workers]
    step("состарить черновик на 31 день; исполнитель не трогаем")
    svc.db.sql("UPDATE reports.author_draft SET created_at = now() - interval '31 days'")
    t0 = time.monotonic()
    with svc.author_client() as c:
        wait_until(lambda: c.get(f"/v1/author/drafts/{d['draft_id']}").status_code == 410, 30,
                   "410 по плановой уборке", every=1)
    step("уборка по расписанию за %.0f с", time.monotonic() - t0)
    assert [p.pid for p in svc.workers] == pids, "исполнитель перезапускался"
    step("A42: отчёт не публиковался, черновиков не осталось → строки package нет, id свободен")
    left = svc.db.sql(f"SELECT count(*) FROM reports.package WHERE report_id = '{AUTHOR_REPORT}'").strip()
    assert left == "0", "после уборки единственного черновика id отчёта остался занят"


def test_T47_rollback_after_cleanup(author_service, tmp_path):
    """A41 (R17): версии 1 и 2 были боевыми, их черновики убраны по сроку → откат `publish --version 1` проходит по
    допуску версии; `versions` показывает итог проверок."""
    svc = author_service()
    svc.start()
    w = _ws(svc, tmp_path)
    assert w.draft().json["version"] == 1
    assert w.cli("publish", "--json").code == 0
    p = w.root / "methodology.md"
    p.write_text(p.read_text() + "\nВторая версия.\n")
    d2 = w.draft().json
    assert d2["version"] == 2 and w.cli("publish", "--json").code == 0
    step("убрать черновики обеих версий по сроку")
    svc.db.sql("UPDATE reports.author_draft SET created_at = now() - interval '31 days'")
    for proc in list(svc.workers):
        svc.kill_worker(proc)
    svc.start_worker()
    with svc.author_client() as c:
        wait_until(lambda: c.get(f"/v1/author/drafts/{d2['draft_id']}").status_code == 410, 90,
                   "черновик версии 2 убран", every=2)
    r = w.cli("publish", "--version", "1", "--json")
    assert r.code == 0 and r.json["version"] == 1, svc.masked(r.describe())
    vs = w.cli("versions", "--json").json
    vs = vs if isinstance(vs, list) else vs["versions"]
    assert all(v.get("checks") for v in vs if v["version"] in (1, 2)), f"итог проверок потерян: {vs}"
