"""HTTP API сервиса (`reports-service api`): контракт — `service/openapi.yaml` 1.0.0.

Ошибки — `application/problem+json` с полем `code`; область данных — только из токена; права — на каждом чтении и
записи (R17). Обработчики синхронные по сути (psycopg) и идут в потоках `anyio`.
"""

import json
import time
import uuid
from pathlib import Path

import anyio
import jsonschema
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from neral_reports import canon

from . import API_VERSION, auth, config, db, metrics, version
from .db import Jsonb

ROOT = Path(__file__).resolve().parent.parent
TERMINAL = ("succeeded", "failed", "cancelled")
SLOTS = ("personal", "shared")


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str = "", **extra):
        super().__init__(detail)
        self.status, self.code, self.detail, self.extra = status, code, detail, extra


TITLES = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
          422: "Unprocessable Content", 429: "Too Many Requests", 503: "Service Unavailable"}


def problem_response(p: Problem) -> JSONResponse:
    body = {"type": "about:blank", "title": TITLES.get(p.status, "Error"), "status": p.status, "code": p.code,
            "detail": p.detail, **p.extra}
    return JSONResponse(body, status_code=p.status, media_type="application/problem+json")


def ok(body, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status)


async def sync(fn, *args):
    return await anyio.to_thread.run_sync(fn, *args)


# --- личность и права -----------------------------------------------------------------------------------------

def principal(request: Request) -> auth.Principal:
    try:
        return auth.authenticate(request.headers.get("authorization"))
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
    return canon.dumps(row["scope"] or {}) == canon.dumps(p.scope or {}) and p.may_report(row["report_id"])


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
               "db": "ok" if up else "down"}, 200 if up else 503)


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


def _create_run(p: auth.Principal, body: dict) -> tuple[dict, int]:
    report, params = body.get("report"), body.get("params", {})
    context, slot = body.get("context") or {}, body.get("slot")
    if not isinstance(report, str) or not report:
        raise Problem(422, "invalid_params", "нужно поле report — id пакета")
    if not isinstance(params, dict) or not isinstance(context, dict):
        raise Problem(422, "invalid_params", "params и context — JSON-объекты")
    if slot is not None and slot not in SLOTS:
        raise Problem(422, "invalid_params", "slot — personal или shared")
    need(p, "viewer")
    if p.document_id:
        raise Problem(403, "forbidden", "токен ссылки — только чтение документа")
    if not p.may_report(report):
        raise Problem(403, "forbidden", f"пакет {report} вне reports токена")
    with db.pool().conn() as c:
        pv = _published(c, p.installation, report)
        if pv is None:
            raise Problem(404, "report_not_found", f"пакет {report} не опубликован")
        errs = [e.message for e in jsonschema.Draft202012Validator(pv["meta"].get("params") or {}).iter_errors(params)]
        if errs:
            raise Problem(422, "invalid_params", "; ".join(errs[:5]))
        dedup = canon.sha256({"installation": p.installation, "package": pv["hash"], "params": params,
                              "context": context, "slot": slot, "scope": p.scope, "sub": p.sub})
        for _ in range(5):
            run_id = "r_" + uuid.uuid4().hex
            row = db.one(c, """
                INSERT INTO reports.run (id, installation, report_id, package_version_id, params, context, slot,
                                         slot_key, scope, sub, dedup_key)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (dedup_key) WHERE status IN ('queued', 'running') DO NOTHING RETURNING id, status""",
                run_id, p.installation, report, pv["id"], Jsonb(params), Jsonb(context), slot,
                slot_key(p, report, context, slot), Jsonb(p.scope), p.sub, dedup)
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
    p = principal(request)
    body = await body_json(request)
    res, status = await sync(_create_run, p, body)
    return ok(res, status)


def _load_run(p: auth.Principal, run_id: str) -> dict:
    with db.pool().conn() as c:
        row = db.one(c, "SELECT * FROM reports.run WHERE id = %s", run_id)
    if row is None or not same_area(p, row) or p.document_id:
        raise Problem(404, "not_found", "прогона нет")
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
    p = principal(request)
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
    p = principal(request)
    return ok(await sync(_cancel, p, request.path_params["run_id"]), 202)


def _trace(p: auth.Principal, run_id: str) -> dict:
    need(p, "debugger")
    row = _load_run(p, run_id)
    if row["trace"] is None:
        raise Problem(404, "not_found", "трейса ещё нет: прогон не завершён")
    return row["trace"]


async def get_trace(request: Request):
    p = principal(request)
    return ok(await sync(_trace, p, request.path_params["run_id"]))


def _events_after(run_id: str, after: int) -> tuple[list[dict], str]:
    with db.pool().conn() as c:
        rows = db.all_(c, "SELECT seq, event, data FROM reports.run_event WHERE run_id = %s AND seq > %s "
                          "ORDER BY seq LIMIT 500", run_id, after)
        st = db.one(c, "SELECT status FROM reports.run WHERE id = %s", run_id)
    return rows, st["status"] if st else "failed"


async def run_events(request: Request):
    p = principal(request)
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
    if row is None or not same_area(p, row) or (p.document_id and p.document_id != doc_id):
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
    p = principal(request)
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
    p = principal(request)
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
    p = principal(request)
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
    p = principal(request)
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
    p = principal(request)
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
    p = principal(request)
    return ok(await sync(_slot, p, request.query_params))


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
    p = principal(request)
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
    p = principal(request)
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
    Route("/v1/documents/{doc_id}", get_document),
    Route("/v1/snapshots/{snap_id}", get_snapshot),
    Route("/v1/slots", get_slot),
    Route("/v1/admin/packages:sync", admin_sync, methods=["POST"]),
    Route("/v1/admin/syncs/{sync_id}", admin_get_sync),
]


def create_app() -> Starlette:
    return Starlette(routes=routes, exception_handlers={Problem: on_problem, db.DbUnavailable: on_db_down,
                                                        config.ConfigError: on_config})
