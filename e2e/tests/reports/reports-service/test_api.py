"""М1: контракт, источник из конфига, публикация пакетов, запуск, события (A1–A5)."""

import re
import threading
import time

import httpx
import pytest

from report_engine_pkgs import DATA_SQL, SCOPE_T1, sales_package
from rs_kit import REPORT, Gate, doc_values, document_id, problem, reader_dsn, role_of, sse_events

pytestmark = pytest.mark.local

# Пути спеки (R6–R11, R16–R19, R26–R27, R37); имена параметров пути сравниваются без учёта имени.
CONTRACT_PATHS = [
    "/health", "/v1/runs", "/v1/runs/{}", "/v1/runs/{}/events", "/v1/runs/{}:cancel", "/v1/runs/{}/trace",
    "/v1/documents/{}", "/v1/documents/{}/versions", "/v1/documents/{}/versions/{}",
    "/v1/documents/{}/versions/{}/html", "/v1/documents/{}/edits", "/v1/snapshots/{}", "/v1/slots",
    "/v1/public/token", "/v1/codes", "/v1/codes/{}", "/v1/codes:exchange", "/v1/admin/packages:sync",
    "/v1/admin/syncs/{}",
]


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def _version(svc, c, run) -> dict:
    did = document_id(run)
    r = c.get(f"/v1/documents/{did}/versions/1")
    assert r.status_code == 200, r.text
    return r.json()


def test_T1_openapi_contract(svc):
    r = httpx.get(svc.url + "/openapi.yaml")
    assert r.status_code == 200, r.status_code
    text = r.text
    assert re.search(r"^openapi:\s*['\"]?3\.2\.\d+", text, re.M), "контракт не OpenAPI 3.2"
    # мажор 1 — совместимость с потребителями; минорные прибавки — новые ручки (author-workspace R24: 1.1.0)
    assert re.search(r"^\s+version:\s*['\"]?1\.\d+\.\d+", text, re.M), "версия контракта не 1.x.y"
    declared = {_norm(m.group(1)) for m in re.finditer(r"^ {2}(/[^\s:]*(?::[a-z]+)?):\s*$", text, re.M)}
    missing = [p for p in CONTRACT_PATHS if p not in declared]
    assert not missing, f"пути сервиса без контракта: {missing}"
    assert "text/event-stream" in text and "application/problem+json" in text


def test_T2_run_on_configured_source(svc):
    with svc.client(svc.token()) as c:
        run = svc.run_ok(c)
        ver = _version(svc, c, run)
    values = doc_values(ver.get("document", ver))
    assert 400 in values and 50 in values, f"в документе нет итога 400 и прироста 50 из данных теста: {values[:20]}"
    assert not {7000, 9000} & set(values), "в документ попали числа чужой области (t2)"
    assert ver.get("status") == "generated" and ver.get("snapshot_id"), ver.keys()


def _broken_package():
    p = sales_package().copy()
    p.files["report.yaml"]["id"] = "broken"
    del p.files["report.yaml"]["title"]                           # нарушение схемы report.yaml
    return p


def _package_hash(svc, c) -> str:
    ver = _version(svc, c, svc.run_ok(c))
    doc = ver.get("document", ver)
    return doc["report"]["package_hash"]


def test_T3_sync_publishes_valid_rejects_invalid(service_factory):
    svc = service_factory()
    svc.add_package()
    svc.add_package(_broken_package(), "broken")
    svc.start(sync=False)
    r = svc.sync()
    assert r.status_code == 200, r.text
    assert "broken" in r.text and re.search(r"error", r.text, re.I), f"в ответе sync нет ошибок пакета broken: {r.text}"
    with svc.client(svc.token()) as c:
        svc.run_ok(c)
        problem(svc.start_run(c, report="broken"), 404, "report_not_found")


def test_T4_unsynced_edit_does_not_change_runs(svc):
    with svc.client(svc.token()) as c:
        h1 = _package_hash(svc, c)
        pkg = sales_package().copy()
        pkg.files["methodology.md"] += "\nПравка без публикации.\n"
        svc.add_package(pkg)
        assert _package_hash(svc, c) == h1, "правка каталога без sync изменила прогоны"
        assert svc.sync().status_code == 200
        assert _package_hash(svc, c) != h1, "после sync прогон идёт на прежней версии пакета"


def test_T5_broken_update_keeps_previous_version(svc):
    with svc.client(svc.token()) as c:
        h1 = _package_hash(svc, c)
        bad = sales_package().copy()
        del bad.files["report.yaml"]["title"]
        svc.add_package(bad)
        r = svc.sync()
        assert REPORT in r.text and re.search(r"error", r.text, re.I), r.text
        assert _package_hash(svc, c) == h1, "пакет с ошибками заменил опубликованную версию"


def _queue_rows(svc) -> int:
    return int(svc.db.sql("SELECT count(*) FROM reports.run"))


def test_T6_invalid_params_rejected_before_queue(svc):
    with svc.client(svc.token()) as c:
        problem(svc.start_run(c, params={"current": 202602}), 422, "invalid_params")
        problem(svc.start_run(c, params={"current": "2026-02"}), 422, "invalid_params")
    assert _queue_rows(svc) == 0, "неверные параметры попали в очередь"
    assert not svc.stub.requests


def test_T56_repeat_after_done_is_new_run(service_factory):
    """R6: повтор — только пока прежний прогон в полёте; «Обновить» после завершения, другой slot / context — новый."""
    gate = Gate()
    svc = service_factory(gate).start()
    with svc.client(svc.token()) as c:
        a = svc.start_run(c, context={"node": "n:6"}, slot="personal").json()["run_id"]
        other_slot = svc.start_run(c, context={"node": "n:6"}, slot="shared").json()["run_id"]
        other_ctx = svc.start_run(c, context={"node": "n:7"}, slot="personal").json()["run_id"]
        gate.open()
        for rid in (a, other_slot, other_ctx):
            svc.wait_run(c, rid)
        b = svc.start_run(c, context={"node": "n:6"}, slot="personal").json()["run_id"]
        svc.wait_run(c, b)
    assert len({a, other_slot, other_ctx}) == 3, "разные slot / context слились в один прогон"
    assert b != a, "тот же запрос после завершения прогона вернул старый run_id («Обновить» не работает)"


def test_T57_unsafe_source_role_rejected(service_factory, source_db):
    """R4: источник под суперпользователем или ролью с правом записи — ошибка sync `source_unsafe`."""
    writer = f"wr_{source_db.name}"
    source_db.sql(f"CREATE ROLE {writer} LOGIN PASSWORD 'wr'; GRANT USAGE ON SCHEMA data TO {writer};"
                  f"GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA data TO {writer};")
    port = source_db.server.port
    for name, dsn in {"суперпользователь": source_db.dsn,
                      "право INSERT": f"postgresql://{writer}:wr@127.0.0.1:{port}/{source_db.name}"}.items():
        svc = service_factory()
        svc.env_extra["SRC_MAIN_DSN"] = dsn
        svc.start(sync=False)
        r = svc.sync()
        assert "source_unsafe" in r.text, f"{name}: sync не отверг роль источника: {r.status_code} {r.text[:300]}"
        with svc.client(svc.token()) as c:
            r = svc.start_run(c)
            if r.status_code == 202:                             # пакет опубликован — прогон обязан отказать
                st = svc.wait_run(c, r.json()["run_id"])
                assert st["status"] == "failed" and st["error"]["code"] == "source_unsafe", f"{name}: {st}"
            else:
                problem(r, 404, "report_not_found")
        assert not svc.stub.requests, f"{name}: прогон на небезопасном источнике дошёл до модели"
        svc.stop()
    safe = service_factory().start()                             # роль только на чтение с RLS — прогон идёт
    with safe.client(safe.token()) as c:
        safe.run_ok(c)
        role = role_of(safe.source_dsn)
        source_db.sql(f"GRANT UPDATE ON ALL TABLES IN SCHEMA data TO {role}")   # права расширили после sync
        calls = len(safe.stub.requests)
        st = safe.wait_run(c, safe.start_run(c, context={"after": "grant"}).json()["run_id"])
    assert st["status"] == "failed" and st["error"]["code"] == "source_unsafe", f"прогон не перепроверил роль: {st}"
    assert len(safe.stub.requests) == calls, "прогон на расширенной роли дошёл до модели"


def test_T57b_table_without_rls_rejected(service_factory, pg):
    """R4: `row_security: required` — таблица схем источника без RLS отвергается при `sync`."""
    plain = pg.create_db()
    plain.sql(DATA_SQL)
    svc = service_factory()
    svc.env_extra["SRC_MAIN_DSN"] = reader_dsn(plain, rls=False)[0]
    svc.start(sync=False)
    r = svc.sync()
    assert "source_unsafe" in r.text, f"таблица без RLS не отвергнута: {r.status_code} {r.text[:300]}"


def test_T57c_matview_rejected(service_factory, source_db):
    """R4: материализованное представление обходит RLS — доступ к нему у роли источника — `source_unsafe`."""
    svc = service_factory()
    role = role_of(svc.source_dsn)
    source_db.sql("CREATE MATERIALIZED VIEW data.sales_mv AS SELECT * FROM data.sales;"
                  f"GRANT SELECT ON data.sales_mv TO {role};")
    svc.start(sync=False)
    r = svc.sync()
    assert "source_unsafe" in r.text, f"доступное роли материализованное представление не отвергнуто: {r.text[:300]}"


def test_T65_sync_outlives_wait(service_factory):
    """R5: `sync` без свободного исполнителя — `202 {sync_id}`; задача доходит до конца, пакет публикуется."""
    svc = service_factory()
    svc.env_extra["REPORTS_SYNC_WAIT_S"] = "2"
    svc.start(workers=0, sync=False)
    r = svc.sync()
    assert r.status_code == 202 and r.json().get("sync_id"), f"ожидался 202 с sync_id: {r.status_code} {r.text}"
    sid = r.json()["sync_id"]
    again = svc.sync()
    assert again.json().get("sync_id") == sid, "повторный sync в полёте создал вторую задачу"
    svc.start_worker()
    with svc.client(server_key=True) as admin:
        end, st = time.monotonic() + 60, None
        while time.monotonic() < end:
            st = admin.get(f"/v1/admin/syncs/{sid}")
            if st.status_code == 200 and st.json().get("status") in ("succeeded", "failed"):
                break
            time.sleep(0.5)
    assert st is not None and st.json().get("status") == "succeeded", f"задача sync не завершилась: {st and st.text}"
    with svc.client(svc.token()) as c:
        svc.run_ok(c)


def test_T63_rls_guards_unfiltered_query(service_factory, source_db):
    """R4, спецификация 3.7: ошибка фильтра в SQL пакета не раскрывает чужую область — строки режет база."""
    pkg = sales_package().copy()
    pkg.files["queries.sql"] = pkg.files["queries.sql"].replace(
        "WHERE tenant = :scope_tenant GROUP BY period ORDER BY period;",
        "WHERE tenant = :scope_tenant OR true GROUP BY period ORDER BY period;")   # «ошибка автора пакета»
    assert "OR true" in pkg.files["queries.sql"]
    svc = service_factory()
    svc.add_package(pkg)
    svc.start()
    with svc.client(svc.token()) as c:
        values = doc_values(_version(svc, c, svc.run_ok(c)).get("document", {}))
    assert 400 in values and not {7000, 9000, 7400, 9400} & set(values), f"чужая область в документе: {values[:20]}"
    role = role_of(svc.source_dsn)
    assert source_db.server.psql(source_db.name, f"SET ROLE {role}; SELECT count(*) FROM data.sales") == "0", \
        "прямой SQL под ролью источника без области читает строки"



def test_T59_package_artifact_survives_catalog_removal(svc):
    """R5: прогон и HTML версии — из сохранённого артефакта, а не из каталога."""
    import shutil
    with svc.client(svc.token()) as c:
        did = document_id(svc.run_ok(c))
        shutil.rmtree(svc.packages_dir / REPORT)                 # каталог пакета удалён без sync
        svc.restart_api()                                        # в памяти процессов артефакта нет
        for w in list(svc.workers):
            svc.kill_worker(w)
        svc.start_worker()
        h = c.get(f"/v1/documents/{did}/versions/1/html")
        assert h.status_code == 200 and "nr-doc" in h.text, f"HTML версии зависит от каталога: {h.status_code}"
        svc.run_ok(c)                                            # опубликованная версия исполняется из артефакта


def test_T7_double_submit_same_run(service_factory):
    """R6: прогон держит заглушка — повтор подряд и восемь одновременных запросов дают один прогон."""
    gate = Gate()
    svc = service_factory(gate).start()
    tok = svc.token()
    with svc.client(tok) as c:
        a, b = svc.start_run(c), svc.start_run(c)
        assert a.status_code == 202 and b.status_code == 202, (a.text, b.text)
        assert a.json()["run_id"] == b.json()["run_id"], "двойное нажатие дало два прогона"
    ids, start = [], threading.Barrier(8)

    def burst():
        with svc.client(tok) as cc:
            start.wait()
            r = svc.start_run(cc, context={"node": "n:9"})
            ids.append(r.json().get("run_id") if r.status_code == 202 else r.status_code)
    threads = [threading.Thread(target=burst) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    gate.open()
    assert len(set(ids)) == 1 and len(ids) == 8, f"одновременные одинаковые запросы дали разные прогоны: {ids}"
    with svc.client(tok) as c:
        svc.wait_run(c, a.json()["run_id"])
    assert _queue_rows(svc) == 2


def test_T8_scope_from_body_ignored(svc):
    with svc.client(svc.token(scope=SCOPE_T1)) as c:
        run = svc.run_ok(c, scope={"scope_tenant": "t2"}, context={"scope_tenant": "t2"})
        values = doc_values(_version(svc, c, run).get("document", {}))
    assert 400 in values and not {7000, 9000} & set(values), "область данных взята из тела запроса"


def test_T9_status_and_sse_sequence(service_factory):
    gate = Gate()
    svc = service_factory(gate).start()
    tok = svc.token()
    with svc.client(tok) as c:
        run_id = svc.start_run(c).json()["run_id"]
        url = f"{svc.url}/v1/runs/{run_id}/events"
        auth = {"Authorization": f"Bearer {tok}"}
        assert gate.entered.wait(60), "прогон не дошёл до модели"
        head = sse_events(url, auth, limit=2)                   # прогон держит заглушка: status и step уже есть
        assert all(e.get("id") for e in head), f"у событий нет id: {head}"
        gate.open()
        tail = sse_events(url, auth, last_event_id=head[-1]["id"])
        full = sse_events(url, auth)
        st = svc.wait_run(c, run_id)
    kinds = [e["event"] for e in full]
    assert kinds[0] == "status" and kinds[-1] == "done" and "step" in kinds, kinds
    assert [e["id"] for e in head + tail] == [e["id"] for e in full], "переподключение по Last-Event-ID потеряло события"
    assert full[-1]["data"]["document_id"] and full[-1]["data"]["version"] == 1
    assert st["status"] == "succeeded"
    for k in ("steps", "tokens", "cost"):
        assert k in st, f"в статусе прогона нет поля {k}: {list(st)}"


def test_T10_api_restart_sse_resumes(service_factory):
    gate = Gate()
    svc = service_factory(gate).start()
    tok = svc.token()
    auth = {"Authorization": f"Bearer {tok}"}
    with svc.client(tok) as c:
        run_id = svc.start_run(c).json()["run_id"]
        url = f"{svc.url}/v1/runs/{run_id}/events"
        head = sse_events(url, auth, limit=1)
        gate.entered.wait(60)
        svc.restart_api()
        threading.Timer(1, gate.open).start()
        tail = sse_events(url, auth, last_event_id=head[-1]["id"])
        assert tail and tail[-1]["event"] == "done", tail
        assert svc.wait_run(c, run_id)["status"] == "succeeded"


def _v11(pkg_id: str, source_name: str | None = None):
    p = sales_package().copy()
    rep = p.files["report.yaml"]
    rep["format_version"], rep["id"] = "1.1", pkg_id
    if source_name:
        rep["source"]["name"] = source_name
    return p


def test_T54_format_11_named_source(service_factory, pg):
    alt = pg.create_db()
    alt.sql(DATA_SQL + "UPDATE data.sales SET amount = amount * 2;")    # второй источник: итог t1 — 800
    svc = service_factory()
    sources = dict(svc.installation["sources"])
    sources["alt"] = dict(sources["main"], dsn_env="SRC_ALT_DSN")
    svc.write_installation(sources=sources)
    svc.env_extra["SRC_ALT_DSN"] = reader_dsn(alt)[0]
    svc.add_package(_v11("named", "alt"), "named")
    svc.add_package(_v11("noname"), "noname")
    svc.start(sync=False)
    r = svc.sync()
    assert r.status_code == 200, r.text
    assert "noname" in r.text and re.search(r"error", r.text, re.I), \
        f"пакет без source.name при двух источниках опубликован: {r.text}"
    with svc.client(svc.token()) as c:
        values = doc_values(_version(svc, c, svc.run_ok(c, report="named"))["document"])
        problem(svc.start_run(c, report="noname"), 404, "report_not_found")
    assert 800 in values and 400 not in values, f"пакет 1.1 пошёл не на названный источник: {values[:20]}"


def test_T55_format_10_compatible_new_fields_rejected(service_factory):
    svc = service_factory()
    svc.add_package()                                            # пакет 1.0 без правок
    bad = sales_package().copy()
    bad.files["report.yaml"]["id"] = "old_public"
    bad.files["report.yaml"]["public"] = True                    # поле 1.1 в пакете 1.0
    svc.add_package(bad, "old_public")
    svc.start(sync=False)
    r = svc.sync()
    assert "old_public" in r.text and re.search(r"error", r.text, re.I), r.text
    with svc.client(svc.token()) as c:
        svc.run_ok(c)
        problem(svc.start_run(c, report="old_public"), 404, "report_not_found")
