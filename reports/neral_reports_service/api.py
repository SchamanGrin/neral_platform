"""HTTP API сервиса (`reports-service api`): контракт — `service/openapi.yaml` 1.1.0.

Ошибки — `application/problem+json` с полем `code`; область данных — только из токена; права — на каждом чтении и
записи (R17). Обработчики синхронные по сути (psycopg) и идут в потоках `anyio`.
"""

import copy
import dataclasses
import json
import time
import uuid
from pathlib import Path

import anyio
import jsonschema
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from neral_reports import canon

from . import API_VERSION, ENGINE_VERSION, access, auth, config, db, edits, metrics, version, web
from .db import Jsonb

ROOT = Path(__file__).resolve().parent.parent
TERMINAL = ("succeeded", "failed", "cancelled")
SLOTS = ("personal", "shared")


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str = "", **extra):
        super().__init__(detail)
        self.status, self.code, self.detail, self.extra = status, code, detail, extra


TITLES = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
          410: "Gone", 413: "Content Too Large", 422: "Unprocessable Content", 429: "Too Many Requests",
          503: "Service Unavailable", 507: "Insufficient Storage"}


def problem_response(p: Problem) -> JSONResponse:
    body = {"type": "about:blank", "title": TITLES.get(p.status, "Error"), "status": p.status, "code": p.code,
            "detail": p.detail, **p.extra}
    return JSONResponse(body, status_code=p.status, media_type="application/problem+json")


def ok(body, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status)


async def sync(fn, *args):
    return await anyio.to_thread.run_sync(fn, *args)


# --- личность и права -----------------------------------------------------------------------------------------

async def principal(request: Request) -> auth.Principal:
    try:
        return await sync(auth.authenticate, request.headers.get("authorization"))
    except auth.Unauthenticated:
        raise Problem(401, "unauthenticated", "нужен действующий токен встраивания или ключ инсталляции") from None
    except config.ConfigError as e:
        raise Problem(503, "config_error", str(e)) from None


def need(p: auth.Principal, role: str) -> None:
    if not p.has(role):
        raise Problem(403, "forbidden", f"нужна роль {role}")


def same_area(p: auth.Principal, row: dict) -> bool:
    """Объект своей инсталляции и области; ключ инсталляции видит всю инсталляцию."""
    if row["installation"] != p.installation:
        return False
    if p.kind == "server":
        return True
    if p.kind == "public" and row.get("sub") != p.sub and row.get("slot") != "shared":
        return False                        # аноним видит свои документы и общий слот (R16)
    return canon.dumps(row["scope"] or {}) == canon.dumps(p.scope or {}) and p.may_report(row["report_id"])


def client_ip(request: Request) -> str:
    """Адрес клиента: прямое соединение (за Caddy uvicorn берёт его из X-Forwarded-For, --proxy-headers)."""
    return request.client.host if request.client else ""


async def body_json(request: Request) -> dict:
    try:
        data = await request.json()
    except ValueError:
        raise Problem(400, "bad_request", "тело запроса — не JSON") from None
    if not isinstance(data, dict):
        raise Problem(400, "bad_request", "тело запроса — JSON-объект")
    return data


# --- служебные ------------------------------------------------------------------------------------------------

def _db_ok() -> bool:
    try:
        with db.pool().conn() as c:
            db.one(c, "SELECT 1")
        return True
    except db.DbUnavailable:
        return False


async def health(request: Request):
    up = await sync(_db_ok)
    return ok({"status": "ok" if up else "degraded", "version": version(), "api": API_VERSION,
               "engine_version": ENGINE_VERSION, "db": "ok" if up else "down"}, 200 if up else 503)


async def metrics_view(request: Request):
    text = await sync(metrics.render)
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")


async def openapi(request: Request):
    text = (ROOT / "service" / "openapi.yaml").read_text(encoding="utf-8")
    return PlainTextResponse(text, media_type="application/yaml; charset=utf-8")


# --- прогоны --------------------------------------------------------------------------------------------------

def _published(c, inst: str, report: str) -> dict | None:
    return db.one(c, "SELECT v.id, v.hash, v.meta FROM reports.package p JOIN reports.package_version v "
                     "ON v.id = p.version_id WHERE p.installation = %s AND p.report_id = %s", inst, report)


def slot_key(p: auth.Principal, report: str, context: dict, slot: str | None) -> str | None:
    if slot is None:
        return None
    return canon.sha256({"installation": p.installation, "report": report, "context": context, "scope": p.scope,
                         "slot": slot, "sub": p.sub if slot == "personal" else None})


def default_params(schema: dict) -> dict:
    """Значения `default` схемы параметров пакета — для запуска без поля `params` (виджет, iframe; R6)."""
    props = (schema or {}).get("properties") or {}
    return {k: copy.deepcopy(v["default"]) for k, v in props.items() if isinstance(v, dict) and "default" in v}


def _rate_limit(c, p: auth.Principal, client_ip: str) -> None:
    """Режим public: не больше `public_runs_per_ip_hour` запусков в час с одного адреса (R16)."""
    inst = config.installation(p.installation)
    limit = int((inst.limits if inst else {}).get("public_runs_per_ip_hour") or 10)
    db.one(c, "SELECT pg_advisory_xact_lock(hashtext(%s))", f"rate:{p.installation}:{client_ip}")
    n = db.one(c, "SELECT count(*) AS n FROM reports.run WHERE installation = %s AND client_ip = %s "
                  "AND created_at > now() - interval '1 hour'", p.installation, client_ip)["n"]
    if n >= limit:
        raise Problem(429, "rate_limited", f"не больше {limit} запусков в час с одного адреса")


def _create_run(p: auth.Principal, body: dict, client_ip: str | None = None) -> tuple[dict, int]:
    report, params = body.get("report"), body.get("params")
    context, slot = body.get("context") or {}, body.get("slot")
    if not isinstance(report, str) or not report:
        raise Problem(422, "invalid_params", "нужно поле report — id пакета")
    if not isinstance(params or {}, dict) or not isinstance(context, dict):
        raise Problem(422, "invalid_params", "params и context — JSON-объекты")
    if slot is not None and slot not in SLOTS:
        raise Problem(422, "invalid_params", "slot — personal или shared")
    need(p, "viewer")
    if p.document_id:
        raise Problem(403, "forbidden", "токен ссылки — только чтение документа")
    if not p.may_report(report):
        raise Problem(403, "forbidden", f"пакет {report} вне reports токена")
    if p.kind == "server" and "scope" in body:           # ключ инсталляции передаёт область в теле (R18)
        if not isinstance(body["scope"], dict):
            raise Problem(422, "invalid_params", "scope — JSON-объект")
        p = dataclasses.replace(p, scope=body["scope"])
    if p.kind == "public" and not p.scope:
        raise Problem(403, "forbidden", "у инсталляции public не задана public_scope")
    with db.pool().conn() as c:
        pv = _published(c, p.installation, report)
        if pv is None:
            raise Problem(404, "report_not_found", f"пакет {report} не опубликован")
        if p.kind == "public" and not pv["meta"].get("public"):
            raise Problem(403, "forbidden", f"пакет {report} не опубликован для public")
        if params is None:
            params = default_params(pv["meta"].get("params"))
        errs = [e.message for e in jsonschema.Draft202012Validator(pv["meta"].get("params") or {}).iter_errors(params)]
        if errs:
            raise Problem(422, "invalid_params", "; ".join(errs[:5]))
        if p.kind == "server":
            errs = [e.message for e in jsonschema.Draft202012Validator(pv["meta"].get("scope") or {})
                    .iter_errors(p.scope)]
            if errs:
                raise Problem(422, "invalid_params", "scope: " + "; ".join(errs[:5]))
        if p.kind == "public":
            _rate_limit(c, p, client_ip or "")
        dedup = canon.sha256({"installation": p.installation, "package": pv["hash"], "params": params,
                              "context": context, "slot": slot, "scope": p.scope, "sub": p.sub})
        for _ in range(5):
            run_id = "r_" + uuid.uuid4().hex
            row = db.one(c, """
                INSERT INTO reports.run (id, installation, report_id, package_version_id, params, context, slot,
                                         slot_key, scope, sub, dedup_key, client_ip)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (dedup_key) WHERE status IN ('queued', 'running') DO NOTHING RETURNING id, status""",
                run_id, p.installation, report, pv["id"], Jsonb(params), Jsonb(context), slot,
                slot_key(p, report, context, slot), Jsonb(p.scope), p.sub, dedup,
                client_ip if p.kind == "public" else None)
            if row:
                db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'status', %s)",
                       run_id, Jsonb({"status": "queued"}))
                return _run_ref(row), 202
            row = db.one(c, "SELECT id, status, document_id FROM reports.run WHERE dedup_key = %s "
                            "AND status IN ('queued', 'running')", dedup)
            if row:
                return _run_ref(row), 202
    raise Problem(503, "unavailable", "не удалось поставить прогон в очередь")


def _run_ref(row: dict) -> dict:
    return {"run_id": row["id"], "status": row["status"], "document_id": row.get("document_id"),
            "events": f"/v1/runs/{row['id']}/events"}


async def create_run(request: Request):
    p = await principal(request)
    body = await body_json(request)
    res, status = await sync(_create_run, p, body, client_ip(request))
    return ok(res, status)


def _load_run(p: auth.Principal, run_id: str) -> dict:
    with db.pool().conn() as c:
        row = db.one(c, "SELECT * FROM reports.run WHERE id = %s", run_id)
    if row is None or not same_area(p, row) or p.document_id or (row["draft"] and p.kind != "server"):
        raise Problem(404, "not_found", "прогона нет")          # прогон черновика автора хосту не виден (R11)
    return row


def _ts(v):
    return v.isoformat().replace("+00:00", "Z") if v else None


def run_view(row: dict) -> dict:
    tokens = row["tokens"] or {"input": 0, "output": 0, "llm_calls": 0}
    return {"run_id": row["id"], "report": row["report_id"], "status": row["status"], "params": row["params"],
            "context": row["context"], "slot": row["slot"], "attempts": row["attempts"],
            "steps": row["steps"] or [], "tokens": tokens, "cost": float(row["cost"]) if row["cost"] is not None
            else None, "error": {"code": row["error_code"], "message": row["error_message"]} if row["error_code"]
            else None, "document_id": row["document_id"], "version": 1 if row["document_id"] else None,
            "created_at": _ts(row["created_at"]), "started_at": _ts(row["started_at"]),
            "finished_at": _ts(row["finished_at"]), "events": f"/v1/runs/{row['id']}/events"}


async def get_run(request: Request):
    p = await principal(request)
    row = await sync(_load_run, p, request.path_params["run_id"])
    return ok(run_view(row))


def _cancel(p: auth.Principal, run_id: str) -> dict:
    row = _load_run(p, run_id)
    need(p, "viewer")
    with db.pool().conn() as c:
        n = db.run(c, "UPDATE reports.run SET status = 'cancelled', cancel_requested = true, finished_at = now(), "
                      "error_code = 'cancelled', error_message = 'прогон отменён' "
                      "WHERE id = %s AND status = 'queued'", run_id)
        if n:
            db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'status', %s)",
                   run_id, Jsonb({"status": "cancelled"}))
        else:
            db.run(c, "UPDATE reports.run SET cancel_requested = true WHERE id = %s AND status = 'running'", run_id)
        row = db.one(c, "SELECT * FROM reports.run WHERE id = %s", run_id)
    return run_view(row)


async def cancel_run(request: Request):
    p = await principal(request)
    return ok(await sync(_cancel, p, request.path_params["run_id"]), 202)


def _trace(p: auth.Principal, run_id: str) -> dict:
    need(p, "debugger")
    row = _load_run(p, run_id)
    if row["trace"] is None:
        raise Problem(404, "not_found", "трейса ещё нет: прогон не завершён")
    return row["trace"]


async def get_trace(request: Request):
    p = await principal(request)
    return ok(await sync(_trace, p, request.path_params["run_id"]))


def _events_after(run_id: str, after: int) -> tuple[list[dict], str]:
    with db.pool().conn() as c:
        rows = db.all_(c, "SELECT seq, event, data FROM reports.run_event WHERE run_id = %s AND seq > %s "
                          "ORDER BY seq LIMIT 500", run_id, after)
        st = db.one(c, "SELECT status FROM reports.run WHERE id = %s", run_id)
    return rows, st["status"] if st else "failed"


async def run_events(request: Request):
    p = await principal(request)
    run_id = request.path_params["run_id"]
    await sync(_load_run, p, run_id)
    try:
        last = int(request.headers.get("last-event-id") or 0)
    except ValueError:
        last = 0

    async def stream():
        nonlocal last
        idle = time.monotonic()
        while True:
            rows, status = await sync(_events_after, run_id, last)
            for r in rows:
                last = r["seq"]
                yield f"id: {r['seq']}\nevent: {r['event']}\ndata: {json.dumps(r['data'], ensure_ascii=False)}\n\n"
                if r["event"] in ("done", "error") or (r["event"] == "status" and
                                                       r["data"].get("status") == "cancelled"):
                    return
            if not rows and status in TERMINAL:
                return
            if time.monotonic() - idle > 15:
                idle = time.monotonic()
                yield ": keep-alive\n\n"
            if not rows:
                await anyio.sleep(0.3)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- документы ------------------------------------------------------------------------------------------------

def _load_doc(p: auth.Principal, doc_id: str, c) -> dict:
    row = db.one(c, "SELECT * FROM reports.document WHERE id = %s", doc_id)
    if (row is None or not same_area(p, row) or (p.document_id and p.document_id != doc_id)
            or (row["draft"] and p.kind != "server")):
        raise Problem(404, "not_found", "документа нет")
    return row


def _doc(p: auth.Principal, doc_id: str) -> dict:
    with db.pool().conn() as c:
        d = _load_doc(p, doc_id, c)
        vs = db.all_(c, "SELECT version, status, snapshot_id, author, created_at FROM reports.document_version "
                        "WHERE document_id = %s ORDER BY version", doc_id)
    return {"id": d["id"], "report": d["report_id"], "slot": d["slot"], "context": d["context"],
            "created_at": _ts(d["created_at"]), "run_id": d["run_id"],
            "versions": [{"version": v["version"], "status": v["status"], "snapshot_id": v["snapshot_id"],
                          "author": v["author"], "created_at": _ts(v["created_at"])} for v in vs]}


async def get_document(request: Request):
    p = await principal(request)
    return ok(await sync(_doc, p, request.path_params["doc_id"]))


def _version_row(p: auth.Principal, doc_id: str, n: str) -> dict:
    try:
        n = int(n)
    except ValueError:
        raise Problem(404, "not_found", "версии нет") from None
    with db.pool().conn() as c:
        _load_doc(p, doc_id, c)
        v = db.one(c, "SELECT * FROM reports.document_version WHERE document_id = %s AND version = %s", doc_id, n)
    if v is None:
        raise Problem(404, "not_found", "версии нет")
    return v


async def get_version(request: Request):
    p = await principal(request)
    v = await sync(_version_row, p, request.path_params["doc_id"], request.path_params["n"])
    return ok({"document_id": v["document_id"], "version": v["version"], "status": v["status"],
               "snapshot_id": v["snapshot_id"], "author": v["author"], "created_at": _ts(v["created_at"]),
               "document": v["document"]})


def _html(p: auth.Principal, doc_id: str, n: str) -> str:
    from neral_reports.render import build_html

    from . import artifacts
    v = _version_row(p, doc_id, n)
    return build_html(v["document"], artifacts.extract(v["package_version_id"]))


async def get_version_html(request: Request):
    p = await principal(request)
    html = await sync(_html, p, request.path_params["doc_id"], request.path_params["n"])
    return Response(html, media_type="text/html; charset=utf-8",
                    headers={"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})


def _delete_version(p: auth.Principal, doc_id: str, n: str) -> None:
    need(p, "editor")
    v = _version_row(p, doc_id, n)
    with db.pool().conn() as c:
        db.one(c, "SELECT id FROM reports.document WHERE id = %s FOR UPDATE", doc_id)
        db.run(c, "DELETE FROM reports.document_version WHERE document_id = %s AND version = %s", doc_id,
               v["version"])
        left = db.one(c, "SELECT count(*) AS n FROM reports.document_version WHERE document_id = %s", doc_id)["n"]
        if left == 0:
            db.run(c, "DELETE FROM reports.document WHERE id = %s", doc_id)        # слепки — каскадом
        else:
            db.run(c, "DELETE FROM reports.snapshot s WHERE s.document_id = %s AND NOT EXISTS (SELECT 1 FROM "
                      "reports.document_version v WHERE v.snapshot_id = s.id)", doc_id)


async def delete_version(request: Request):
    p = await principal(request)
    await sync(_delete_version, p, request.path_params["doc_id"], request.path_params["n"])
    return Response(status_code=204)


def _snapshot(p: auth.Principal, snap_id: str) -> dict:
    need(p, "debugger")
    with db.pool().conn() as c:
        s = db.one(c, "SELECT id, document_id, content_hash, length(data) AS size, created_at FROM reports.snapshot "
                      "WHERE id = %s", snap_id)
        if s is None:
            raise Problem(404, "not_found", "слепка нет")
        _load_doc(p, s["document_id"], c)
    return {"id": s["id"], "document_id": s["document_id"], "content_hash": s["content_hash"],
            "size_bytes": s["size"], "created_at": _ts(s["created_at"])}


async def get_snapshot(request: Request):
    p = await principal(request)
    return ok(await sync(_snapshot, p, request.path_params["snap_id"]))


def _slot(p: auth.Principal, q) -> dict:
    report, slot = q.get("report"), q.get("slot", "personal")
    try:
        context = json.loads(q.get("context") or "{}")
    except ValueError:
        raise Problem(422, "invalid_params", "context — JSON-объект") from None
    if not report or slot not in SLOTS or not isinstance(context, dict):
        raise Problem(422, "invalid_params", "нужны report, slot (personal | shared) и context (JSON)")
    need(p, "viewer")
    if not p.may_report(report) or p.document_id:
        raise Problem(403, "forbidden", f"пакет {report} вне reports токена")
    key = slot_key(p, report, context, slot)
    with db.pool().conn() as c:
        docs = db.all_(c, "SELECT d.id, d.created_at, d.run_id, (SELECT max(version) FROM reports.document_version v "
                          "WHERE v.document_id = d.id) AS version FROM reports.document d WHERE d.slot_key = %s "
                          "AND d.installation = %s ORDER BY d.created_at DESC LIMIT 20", key, p.installation)
        if not docs:
            raise Problem(404, "not_found", "в слоте нет документа")
        v = db.one(c, "SELECT document -> 'data' AS data FROM reports.document_version WHERE document_id = %s AND "
                      "version = %s", docs[0]["id"], docs[0]["version"])
    return {"document_id": docs[0]["id"], "version": docs[0]["version"], "slot": slot, "report": report,
            "created_at": _ts(docs[0]["created_at"]), "data": (v or {}).get("data"),
            "history": [{"document_id": d["id"], "version": d["version"], "created_at": _ts(d["created_at"])}
                        for d in docs]}


async def get_slot(request: Request):
    p = await principal(request)
    return ok(await sync(_slot, p, request.query_params))


def _edit_prepare(p: auth.Principal, doc_id: str, body: dict) -> tuple[dict, dict, list[dict]]:
    """Проверка правки до раскладки: права, схема, базовая версия → (прежняя версия, новый документ, изменения)."""
    need(p, "editor")
    base, document = body.get("base_version"), body.get("document")
    if not isinstance(base, int) or isinstance(base, bool):
        raise Problem(422, "invalid_document", "нужно base_version — номер версии, от которой правка")
    with db.pool().conn() as c:
        _load_doc(p, doc_id, c)
        last = db.one(c, "SELECT * FROM reports.document_version WHERE document_id = %s ORDER BY version DESC "
                         "LIMIT 1", doc_id)
    _check_base(last, base)
    try:
        new_doc, changes = edits.apply(last["document"], document)
    except edits.InvalidEdit as e:
        raise Problem(422, "invalid_document", str(e), **({"block_id": e.block_id} if e.block_id else {})) from None
    return last, new_doc, changes


def _check_base(last: dict | None, base: int) -> None:
    if last is None or last["version"] != base:
        raise Problem(409, "version_conflict", f"последняя версия — {last['version'] if last else None}, "
                                               f"правка от {base}", current_version=last and last["version"])


def _layout_enqueue(last: dict, new_doc: dict, blocks: list[str]) -> str:
    lid = "l_" + uuid.uuid4().hex
    with db.pool().conn() as c:
        db.run(c, "INSERT INTO reports.layout_check (id, package_version_id, document, blocks) VALUES (%s, %s, %s, %s)",
               lid, last["package_version_id"], Jsonb(new_doc), Jsonb(blocks))
    return lid


def _layout_take(lid: str, final: bool) -> dict | None:
    """Результат проверки или None, пока идёт; готовую (и брошенную по сроку) задачу удаляет."""
    with db.pool().conn() as c:
        row = db.one(c, "SELECT status, result FROM reports.layout_check WHERE id = %s", lid)
        if row and (row["status"] in ("succeeded", "failed") or final):
            db.run(c, "DELETE FROM reports.layout_check WHERE id = %s", lid)
    if row is None or row["status"] not in ("succeeded", "failed"):
        return None
    return row


def _edit_commit(p: auth.Principal, doc_id: str, last: dict, new_doc: dict, changes: list[dict]) -> dict:
    with db.pool().conn() as c:
        _load_doc(p, doc_id, c)
        db.one(c, "SELECT id FROM reports.document WHERE id = %s FOR UPDATE", doc_id)
        cur = db.one(c, "SELECT version FROM reports.document_version WHERE document_id = %s ORDER BY version DESC "
                        "LIMIT 1", doc_id)
        _check_base(cur, last["version"])
        n = last["version"] + 1
        row = db.one(c, "INSERT INTO reports.document_version (document_id, version, status, snapshot_id, "
                        "package_version_id, document, author) VALUES (%s, %s, 'edited', %s, %s, %s, %s) "
                        "RETURNING created_at", doc_id, n, last["snapshot_id"], last["package_version_id"],
                     Jsonb(new_doc), p.sub)
        db.run(c, "INSERT INTO reports.document_edit (document_id, version, author, changes, created_at) "
                  "VALUES (%s, %s, %s, %s, %s)", doc_id, n, p.sub, Jsonb(changes), row["created_at"])
    return {"document_id": doc_id, "version": n, "status": "edited", "snapshot_id": last["snapshot_id"],
            "author": p.sub, "created_at": _ts(row["created_at"]), "document": new_doc}


async def put_version(request: Request):
    """Правка → новая неизменяемая версия `edited` и запись журнала атомарно (R26, R27). Раскладку листов
    проверяет исполнитель (браузер — только у `worker`, R30); API ждёт результат до `REPORTS_LAYOUT_WAIT_S`."""
    p = await principal(request)
    body = await body_json(request)
    doc_id = request.path_params["doc_id"]
    last, new_doc, changes = await sync(_edit_prepare, p, doc_id, body)
    lid = await sync(_layout_enqueue, last, new_doc, [ch["block_id"] for ch in changes])
    deadline = time.monotonic() + config.env_float("REPORTS_LAYOUT_WAIT_S", 60)
    while (row := await sync(_layout_take, lid, time.monotonic() >= deadline)) is None:
        if time.monotonic() >= deadline:
            raise Problem(503, "unavailable", "проверка раскладки не успела: исполнитель занят или не запущен")
        await anyio.sleep(0.2)
    if row["status"] == "failed":
        raise Problem(503, "unavailable", (row["result"] or {}).get("error", {}).get("message", "проверка раскладки"))
    issues = (row["result"] or {}).get("issues") or []
    if issues:
        raise Problem(422, "layout_overflow", "правленый блок не помещается в лист: " +
                      "; ".join(f"{i['block']} — {i['detail']}" for i in issues),
                      block_id=issues[0]["block"], blocks=issues)
    return ok(await sync(_edit_commit, p, doc_id, last, new_doc, changes), 201)


def _edits(p: auth.Principal, doc_id: str) -> dict:
    with db.pool().conn() as c:
        _load_doc(p, doc_id, c)
        rows = db.all_(c, "SELECT version, author, changes, created_at FROM reports.document_edit "
                          "WHERE document_id = %s ORDER BY version", doc_id)
    return {"edits": [{"version": r["version"], "author": r["author"], "at": _ts(r["created_at"]),
                       "changes": r["changes"]} for r in rows]}


async def get_edits(request: Request):
    p = await principal(request)
    return ok(await sync(_edits, p, request.path_params["doc_id"]))


# --- коды доступа и режим public (R16, R19) --------------------------------------------------------------------

def _create_code(p: auth.Principal, body: dict) -> dict:
    kind, doc_id = body.get("kind"), body.get("document_id")
    if kind == "author" or p.kind == "author":          # код страницы черновика — только ключом автора (R15)
        if kind != "author" or p.kind != "author":
            raise Problem(403, "forbidden", "код вида author — только ключом автора")
        from .author_web import create_author_code
        return create_author_code(p, body.get("report"))
    if kind not in ("session", "link"):
        raise Problem(422, "invalid_params", "kind — session, link или author")
    need(p, "viewer")
    if p.document_id or p.kind == "public":
        raise Problem(403, "forbidden", "этот токен не выдаёт коды")
    if kind == "link":
        if not isinstance(doc_id, str):
            raise Problem(422, "invalid_params", "для link нужен document_id")
        with db.pool().conn() as c:
            _load_doc(p, doc_id, c)
    else:
        doc_id = None
    return access.create_code(p, kind, doc_id)


async def create_code(request: Request):
    p = await principal(request)
    body = await body_json(request)
    return ok(await sync(_create_code, p, body), 201)


def _exchange(body: dict) -> dict:
    code = body.get("code")
    if not isinstance(code, str) or not code:
        raise Problem(401, "unauthenticated", "код неизвестен")
    try:
        res = access.exchange(code)
    except access.CodeUsed:
        raise Problem(409, "code_used", "код уже использован") from None
    if res is None:
        raise Problem(401, "unauthenticated", "код неизвестен, истёк или отозван")
    return {"token": res["token"], "expires_at": res["expires_at"]}


async def exchange_code(request: Request):
    return ok(await sync(_exchange, await body_json(request)))


def _revoke(p: auth.Principal, code_id: str) -> None:
    need(p, "editor")
    if p.document_id or not access.revoke(p, code_id):
        raise Problem(404, "not_found", "ссылки нет")


async def revoke_code(request: Request):
    p = await principal(request)
    await sync(_revoke, p, request.path_params["code_id"])
    return Response(status_code=204)


async def public_token(request: Request):
    body = await body_json(request)
    res = await sync(access.public_token, body.get("installation"), body.get("sub"))
    if not res:
        raise Problem(403, "forbidden", "инсталляция не в режиме public")
    return ok(res)


# --- администратор --------------------------------------------------------------------------------------------

def _admin(p: auth.Principal) -> None:
    if p.kind != "server":
        raise Problem(403, "forbidden", "вызовы администратора — только ключ инсталляции")


def _sync_view(row: dict) -> dict:
    out = {"sync_id": row["id"], "installation": row["installation"], "status": row["status"],
           "created_at": _ts(row["created_at"]), "finished_at": _ts(row["finished_at"])}
    if row["result"] is not None:
        out["result"] = row["result"]
    return out


def _start_sync(p: auth.Principal) -> dict:
    _admin(p)
    with db.pool().conn() as c:
        row = db.one(c, "INSERT INTO reports.sync (id, installation) VALUES (%s, %s) ON CONFLICT (installation) "
                        "WHERE status IN ('queued', 'running') DO NOTHING RETURNING id",
                     "s_" + uuid.uuid4().hex, p.installation)
        if row is None:
            row = db.one(c, "SELECT id FROM reports.sync WHERE installation = %s AND status IN ('queued', 'running')",
                         p.installation)
    return row["id"]


def _get_sync(p: auth.Principal, sid: str) -> dict:
    _admin(p)
    with db.pool().conn() as c:
        row = db.one(c, "SELECT * FROM reports.sync WHERE id = %s AND installation = %s", sid, p.installation)
    if row is None:
        raise Problem(404, "not_found", "задачи sync нет")
    return row


async def admin_sync(request: Request):
    p = await principal(request)
    sid = await sync(_start_sync, p)
    deadline = time.monotonic() + config.env_float("REPORTS_SYNC_WAIT_S", 120)
    while True:
        row = await sync(_get_sync, p, sid)
        if row["status"] in ("succeeded", "failed"):
            return ok(_sync_view(row))
        if time.monotonic() >= deadline:
            return ok(_sync_view(row), 202)
        await anyio.sleep(0.3)


async def admin_get_sync(request: Request):
    p = await principal(request)
    return ok(_sync_view(await sync(_get_sync, p, request.path_params["sync_id"])))


# --- приложение -----------------------------------------------------------------------------------------------

async def on_problem(request: Request, exc: Problem):
    return problem_response(exc)


async def on_db_down(request: Request, exc: db.DbUnavailable):
    return problem_response(Problem(503, "unavailable", "база сервиса недоступна"))


async def on_config(request: Request, exc: config.ConfigError):
    return problem_response(Problem(503, "config_error", str(exc)))


routes = [
    Route("/health", health),
    Route("/metrics", metrics_view),
    Route("/openapi.yaml", openapi),
    Route("/v1/runs", create_run, methods=["POST"]),
    Route("/v1/runs/{run_id}:cancel", cancel_run, methods=["POST"]),
    Route("/v1/runs/{run_id}/events", run_events),
    Route("/v1/runs/{run_id}/trace", get_trace),
    Route("/v1/runs/{run_id}", get_run),
    Route("/v1/documents/{doc_id}/versions/{n}/html", get_version_html),
    Route("/v1/documents/{doc_id}/versions/{n}", get_version),
    Route("/v1/documents/{doc_id}/versions/{n}", delete_version, methods=["DELETE"]),
    Route("/v1/documents/{doc_id}/edits", get_edits),
    Route("/v1/documents/{doc_id}", get_document),
    Route("/v1/snapshots/{snap_id}", get_snapshot),
    Route("/v1/slots", get_slot),
    Route("/v1/documents/{doc_id}/versions", put_version, methods=["PUT"]),
    Route("/v1/codes", create_code, methods=["POST"]),
    Route("/v1/codes:exchange", exchange_code, methods=["POST"]),
    Route("/v1/codes/{code_id}", revoke_code, methods=["DELETE"]),
    Route("/v1/public/token", public_token, methods=["POST"]),
    Route("/widget/neral-report.js", web.widget),
    Route("/embed/{report}", web.embed_page),
    Route("/r/{doc_id}", web.link_page),
    Route("/documents/{doc_id}", web.document_page),
    Route("/v1/admin/packages:sync", admin_sync, methods=["POST"]),
    Route("/v1/admin/syncs/{sync_id}", admin_get_sync),
]


def create_app() -> Starlette:
    from . import author, author_web
    return Starlette(routes=[*routes, *author.routes, *author_web.routes], middleware=[Middleware(web.Cors)],
                     exception_handlers={Problem: on_problem, db.DbUnavailable: on_db_down,
                                         config.ConfigError: on_config})
