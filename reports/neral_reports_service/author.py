"""Ручки автора `/v1/author/*` (задача author-workspace): описание источников, черновики, версии, публикация.

Все ручки — только ключ автора (`Authorization: Bearer <ключ>`); токен встраивания и ключ CI — `403`. Права ключа
перечитываются из конфига на каждом запросе (R7, R9). Черновик — неизменяемая версия пакета (`package_version`, общая
для всех авторов по хэшу) и запись `author_draft` автора с прогоном в его области (R10, R11). Владелец отчёта, версия
и публикация меняются под блокировкой строки `package` (R19a).
"""

import base64
import binascii
import copy
import json
import re
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

import anyio
import jsonschema
import yaml
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from neral_reports import canon, codes
from neral_reports.package import load_package, resolved
from neral_reports.validate import validate

from . import artifacts, auth, config, db, sources
from .api import Problem, _events_after, _ts, body_json, default_params, ok, principal, sync
from .db import Jsonb
from .owners import lock_package, storage_used

MAX_FILES_BYTES = 10 * 1024 * 1024
REPORT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
TABLE = re.compile(r"([A-Za-z_][A-Za-z0-9_$]*)\.([A-Za-z_][A-Za-z0-9_$]*)")


# --- личность -------------------------------------------------------------------------------------------------

async def author(request: Request) -> auth.Principal:
    p = await principal(request)
    if p.kind != "author":
        raise Problem(403, "forbidden", "ручки автора — только ключ автора")
    return p


def need_right(p: auth.Principal, right: str) -> None:
    if right not in p.author["rights"]:
        raise Problem(403, "forbidden", f"у ключа нет права {right}")


def need_report(p: auth.Principal, report: str) -> None:
    if not isinstance(report, str) or not REPORT_ID.fullmatch(report):
        raise Problem(422, "invalid_params", "report — id отчёта")
    if not p.may_report(report):
        raise Problem(403, "forbidden", f"отчёт {report} вне reports ключа")


def _inst(p: auth.Principal) -> config.Installation:
    inst = config.installation(p.installation)
    if inst is None:
        raise Problem(401, "unauthenticated", "инсталляции ключа нет")
    return inst


def need_source(p: auth.Principal, inst, name: str) -> dict:
    if name not in (inst.sources or {}):
        raise Problem(404, "not_found", f"источника {name} нет")
    if not p.may_source(name):
        raise Problem(403, "source_forbidden", f"источник {name} не открыт ключу автора")
    return inst.sources[name]


async def whoami(request: Request):
    p = await author(request)
    a = p.author
    return ok({"installation": p.installation, "author": a["name"], "key_id": a["key_id"], "rights": a["rights"],
               "reports": p.reports, "sources": a["sources"], "expires": a["expires"]})


# --- источники (R3, R29, R35) ---------------------------------------------------------------------------------

def _sources(p: auth.Principal) -> list[dict]:
    inst = _inst(p)
    return [{"name": n, "kind": (s or {}).get("kind", "postgres"), "schemas": list((s or {}).get("schemas") or [])}
            for n, s in sorted((inst.sources or {}).items()) if p.may_source(n)]


async def list_sources(request: Request):
    p = await author(request)
    return ok(await sync(_sources, p))


def _query_enqueue(p: auth.Principal, name: str, kind: str, args: dict) -> str:
    inst = _inst(p)
    need_source(p, inst, name)
    qid = "q_" + uuid.uuid4().hex
    with db.pool().conn() as c:
        db.run(c, "INSERT INTO reports.source_query (id, installation, source, kind, args, scope) "
                  "VALUES (%s, %s, %s, %s, %s, %s)", qid, p.installation, name, kind, Jsonb(args), Jsonb(p.scope))
    return qid


def _query_take(qid: str, final: bool) -> dict | None:
    with db.pool().conn() as c:
        row = db.one(c, "SELECT status, result FROM reports.source_query WHERE id = %s", qid)
        if row and (row["status"] in ("succeeded", "failed") or final):
            db.run(c, "DELETE FROM reports.source_query WHERE id = %s", qid)
    if row is None or row["status"] not in ("succeeded", "failed"):
        return None
    return row


async def source_query(p: auth.Principal, name: str, kind: str, args: dict):
    """Описание источника считает исполнитель (DSN есть только у него); API ждёт до `REPORTS_SOURCE_WAIT_S`."""
    qid = await sync(_query_enqueue, p, name, kind, args)
    deadline = time.monotonic() + config.env_float("REPORTS_SOURCE_WAIT_S", 60)
    while (row := await sync(_query_take, qid, time.monotonic() >= deadline)) is None:
        if time.monotonic() >= deadline:
            raise Problem(503, "unavailable", "описание источника не успело: исполнитель занят или не запущен")
        await anyio.sleep(0.1)
    res = row["result"] or {}
    if row["status"] == "failed":
        err = res.get("error") or {}
        status = 404 if err.get("code") == "not_found" else 503
        raise Problem(status, err.get("code") or "source_error", err.get("message") or "источник недоступен")
    return res


def _table_arg(request: Request) -> dict:
    m = TABLE.fullmatch(request.path_params["table"])
    if not m:
        raise Problem(422, "invalid_params", "таблица — <схема>.<таблица>")
    return {"schema": m.group(1), "table": m.group(2)}


async def list_tables(request: Request):
    p = await author(request)
    res = await source_query(p, request.path_params["name"], "tables", {})
    return ok(res["tables"])


async def table_columns(request: Request):
    p = await author(request)
    res = await source_query(p, request.path_params["name"], "columns", _table_arg(request))
    return ok({"schema": res["schema"], "name": res["name"], "columns": res["columns"]})


async def table_profile(request: Request):
    p = await author(request)
    args = _table_arg(request)
    col = request.query_params.get("column")
    if col is not None:
        args["column"] = col
    inst = await sync(_inst, p)
    args["min_rows"] = int(inst.limit("profile_min_rows", 5))
    return ok(await source_query(p, request.path_params["name"], "profile", args))


# --- черновики (R10–R13) --------------------------------------------------------------------------------------

def _unpack(files) -> dict[str, bytes]:
    if not isinstance(files, dict) or not files:
        raise Problem(422, "invalid_params", "files — {путь: base64} файлов пакета")
    out, total = {}, 0
    for rel, b64 in files.items():
        parts = PurePosixPath(rel).parts if isinstance(rel, str) else ()
        if (not parts or not isinstance(b64, str) or rel.startswith("/") or "\\" in rel
                or any(x in ("", ".", "..") or x.startswith(".") or x == "__pycache__" for x in parts)):
            raise Problem(422, "invalid_params", f"недопустимый путь файла пакета: {rel!r}")
        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise Problem(422, "invalid_params", f"файл {rel}: не base64") from None
        total += len(data)
        if total > MAX_FILES_BYTES:
            raise Problem(413, "payload_too_large", "файлы пакета больше 10 МБ")
        out[rel] = data
    return out


def _rel_errors(errors: list[dict], root: Path) -> list[dict]:
    out = []
    for e in errors:
        f = e.get("file") or ""
        try:
            f = str(Path(f).resolve().relative_to(root.resolve())) if f else f
        except ValueError:
            f = Path(f).name
        out.append({"file": f, "path": e.get("path") or "", "code": e.get("code"), "message": e.get("message"),
                    "hint": e.get("hint") or codes.hint(e.get("code"))})
    return out


def _invalid(errors: list[dict]) -> Problem:
    return Problem(422, "package_invalid", f"пакет не прошёл проверку: ошибок {len(errors)}", errors=errors)


def _raw_report(root: Path) -> dict | None:
    """`report.yaml` как есть, до проверки пакета; не читается — `None` (ошибку покажет `validate`)."""
    try:
        rep = yaml.safe_load((root / "report.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return rep if isinstance(rep, dict) else None


def draft_source(inst, p: auth.Principal, report: dict) -> str:
    """Источник черновика: `source.name` пакета, иначе единственный открытый ключу, иначе единственный источник
    инсталляции (R35 — до прогона). Выбранный источник записывается в версию — прогоны берут его оттуда."""
    name = (report.get("source") or {}).get("name")
    if not name:
        mine = [s for s in (inst.sources or {}) if p.may_source(s)]
        if len(mine) == 1:
            return mine[0]
        try:
            name, _ = sources.pick(inst, report)
        except sources.SourceConfigError as e:
            raise _invalid([{"file": "report.yaml", "path": "/source/name", "code": "source_config",
                             "message": str(e), "hint": codes.hint("source_config")}]) from None
    if name not in (inst.sources or {}):
        raise _invalid([{"file": "report.yaml", "path": "/source/name", "code": "source_config",
                         "message": f"источника {name} нет в инсталляции", "hint": codes.hint("source_config")}])
    if not p.may_source(name):
        raise Problem(403, "source_forbidden", f"источник {name} не открыт ключу автора")
    return name


def draft_params(rep: dict, params, case) -> dict:
    """Параметры прогона черновика: `--params`, иначе случай `--case`, иначе первый случай, иначе `default` (R11)."""
    schema = rep.get("params") or {}
    cases = rep.get("cases") or []
    if params is not None:
        if not isinstance(params, dict):
            raise Problem(422, "invalid_params", "params — JSON-объект")
    elif case is not None:
        found = [c for c in cases if isinstance(c, dict) and c.get("name") == case]
        if not found:
            raise Problem(422, "invalid_params", f"контрольного случая {case} нет в report.yaml → cases")
        params = copy.deepcopy(found[0].get("params") or {})
    elif cases and isinstance(cases[0], dict):
        params = copy.deepcopy(cases[0].get("params") or {})
    else:
        params = default_params(schema)
    errs = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(params)]
    if errs:
        raise Problem(422, "invalid_params", "; ".join(errs[:5]))
    return params


def draft_url(base: str, inst: str, report: str, draft_id: str) -> str:
    return f"{base}/author/{inst}/{report}/d/{draft_id}"


def _create_draft(p: auth.Principal, body: dict, base: str) -> dict:
    need_right(p, "draft")
    report = body.get("report")
    need_report(p, report)
    files = _unpack(body.get("files"))
    inst = _inst(p)
    with tempfile.TemporaryDirectory(prefix="nr-draft-") as tmp:
        root = Path(tmp)
        for rel, data in files.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
        pre = _raw_report(root)
        if pre is not None and isinstance(pre.get("source"), dict) and isinstance(pre["source"].get("name"), str):
            draft_source(inst, p, pre)                   # права на источник — до проверки пакета (R35)
        v = validate(root)
        if not v["ok"]:
            raise _invalid(_rel_errors(v["errors"], root))
        pkg = load_package(root)
        if pkg.report.get("id") != report:
            raise _invalid([{"file": "report.yaml", "path": "/id", "code": "report_id_mismatch",
                             "message": f"id пакета {pkg.report.get('id')!r} ≠ отчёт {report!r}",
                             "hint": codes.hint("report_id_mismatch")}])
        src = draft_source(inst, p, pkg.report)
        rep = resolved(pkg)
        params = draft_params(rep, body.get("params"), body.get("case"))
        h = pkg.hash()
        stored = artifacts.read_files(root)
    meta = {"title": rep.get("title"), "format_version": str(rep.get("format_version")),
            "public": bool(rep.get("public", False)), "source": src,
            "params": rep.get("params") or {}, "scope": rep.get("scope") or {}}
    a = p.author
    with db.pool().conn() as c:
        quota = inst.limit("storage_quota_bytes")
        if quota is not None and storage_used(c, inst.id) >= int(quota):
            raise Problem(507, "storage_quota_exceeded", "квота хранения инсталляции заполнена")
        pk = lock_package(c, inst.id, report, "author")
        if pk["owner"] != "author":
            raise Problem(409, "report_owned_by_directory", f"отчёт {report} ведёт каталог пакетов инсталляции")
        ver = db.one(c, "SELECT id, number FROM reports.package_version WHERE installation = %s AND report_id = %s "
                        "AND hash = %s", inst.id, report, h)
        if ver is None:
            ver = db.one(c, "INSERT INTO reports.package_version (installation, report_id, hash, meta, files, number, "
                            "source, author, key_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, number",
                         inst.id, report, h, Jsonb(meta), Jsonb(stored), pk["next_number"], src, a["name"],
                         a["key_id"])
            db.run(c, "UPDATE reports.package SET next_number = next_number + 1 WHERE installation = %s "
                      "AND report_id = %s", inst.id, report)
        dedup = canon.sha256({"installation": inst.id, "author": a["name"], "version": ver["id"], "params": params,
                              "scope": p.scope})
        same = db.one(c, "SELECT id, run_id FROM reports.author_draft WHERE dedup_key = %s AND deleted_at IS NULL",
                      dedup)
        if same:
            return {"draft_id": same["id"], "version": ver["number"], "run_id": same["run_id"],
                    "url": draft_url(base, inst.id, report, same["id"])}
        draft_id, run_id = "ad_" + uuid.uuid4().hex, "r_" + uuid.uuid4().hex
        db.run(c, "INSERT INTO reports.run (id, installation, report_id, package_version_id, params, context, scope, "
                  "sub, dedup_key, draft) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true)",
               run_id, inst.id, report, ver["id"], Jsonb(params), Jsonb({}), Jsonb(p.scope), p.sub,
               canon.sha256({"draft": draft_id}))
        db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'status', %s)",
               run_id, Jsonb({"status": "queued"}))
        db.run(c, "INSERT INTO reports.author_draft (id, installation, report_id, version_id, version, author, key_id, "
                  "scope, params, dedup_key, run_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
               draft_id, inst.id, report, ver["id"], ver["number"], a["name"], a["key_id"], Jsonb(p.scope),
               Jsonb(params), dedup, run_id)
        db.run(c, "INSERT INTO reports.author_event (installation, report, version, author, key_id, draft_id, action) "
                  "VALUES (%s, %s, %s, %s, %s, %s, 'draft')", inst.id, report, ver["number"], a["name"], a["key_id"],
               draft_id)
    return {"draft_id": draft_id, "version": ver["number"], "run_id": run_id,
            "url": draft_url(base, inst.id, report, draft_id)}


def base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def create_draft(request: Request):
    p = await author(request)
    body = await body_json(request)
    return ok(await sync(_create_draft, p, body, base_url(request)), 202)


def load_draft(p: auth.Principal, draft_id: str, c) -> dict:
    """Черновик автора при текущих правах ключа (R9a): чужой, вне reports / sources, другая область — 404;
    удалённый по сроку свой — 410."""
    d = db.one(c, "SELECT d.*, v.source FROM reports.author_draft d LEFT JOIN reports.package_version v "
                  "ON v.id = d.version_id WHERE d.id = %s", draft_id)
    if d is None or d["installation"] != p.installation or d["author"] != p.author["name"]:
        raise Problem(404, "not_found", "черновика нет")
    if d["deleted_at"] is not None:
        raise Problem(410, "gone", "черновик удалён по сроку")
    if (not p.may_report(d["report_id"]) or not p.may_source(d["source"])
            or canon.dumps(d["scope"] or {}) != canon.dumps(p.scope or {})):
        raise Problem(404, "not_found", "черновика нет")
    return d


def draft_view(c, d: dict, base: str) -> dict:
    run = db.one(c, "SELECT status, error_code, error_message, document_id FROM reports.run WHERE id = %s",
                 d["run_id"]) if d["run_id"] else None
    st = (run or {}).get("status", "failed")
    status = {"queued": "queued", "running": "running"}.get(st) or (
        ("ready" if d["rendered_at"] else "running") if st == "succeeded" else "failed")
    error = None                       # сбой прогона; `errors` — только ошибки проверки пакета (они — 422 при создании)
    if status == "failed":
        code = (run or {}).get("error_code") or "internal_error"
        error = {"code": code, "message": (run or {}).get("error_message") or "", "hint": codes.hint(code)}
    pages = [f"{base}/v1/author/drafts/{d['id']}/pages/{n}.png" for n in range(1, (d["pages"] or 0) + 1)] \
        if status == "ready" else []
    return {"draft_id": d["id"], "report": d["report_id"], "status": status, "version": d["version"],
            "run_id": d["run_id"], "params": d["params"], "scope": d["scope"], "author": d["author"],
            "key_id": d["key_id"], "errors": [], "error": error, "checks": d["checks"],
            "lint": d["lint"] if status == "ready" else None, "pages": pages,
            "url": draft_url(base, d["installation"], d["report_id"], d["id"]), "created_at": _ts(d["created_at"])}


def _get_draft(p: auth.Principal, draft_id: str, base: str) -> dict:
    with db.pool().conn() as c:
        return draft_view(c, load_draft(p, draft_id, c), base)


async def get_draft(request: Request):
    p = await author(request)
    return ok(await sync(_get_draft, p, request.path_params["draft_id"], base_url(request)))


def _check_draft(p: auth.Principal, draft_id: str) -> dict:
    with db.pool().conn() as c:
        return load_draft(p, draft_id, c)


async def draft_events(request: Request):
    """SSE прогона черновика (R13): события `run_event`; `done` — после PNG и `lint`. Права — на каждом опросе."""
    p = await author(request)
    draft_id = request.path_params["draft_id"]
    run_id = (await sync(_check_draft, p, draft_id))["run_id"]
    try:
        last = int(request.headers.get("last-event-id") or 0)
    except ValueError:
        last = 0

    async def stream():
        nonlocal last
        idle = time.monotonic()
        while True:
            try:
                await sync(_check_draft, p, draft_id)
            except Problem:
                return
            rows, status = await sync(_events_after, run_id, last)
            for r in rows:
                last = r["seq"]
                yield f"id: {r['seq']}\nevent: {r['event']}\ndata: {json.dumps(r['data'], ensure_ascii=False)}\n\n"
                if r["event"] in ("done", "error") or (r["event"] == "status" and
                                                       r["data"].get("status") == "cancelled"):
                    return
            if time.monotonic() - idle > 15:
                idle = time.monotonic()
                yield ": keep-alive\n\n"
            if not rows:
                await anyio.sleep(0.3)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _artifact(p: auth.Principal, draft_id: str, name: str):
    with db.pool().conn() as c:
        d = load_draft(p, draft_id, c)
        if name == "facts":
            if d["facts"] is None:
                raise Problem(404, "not_found", "фактов нет: прогон не завершён")
            return d["facts"]
        run = db.one(c, "SELECT trace, document_id FROM reports.run WHERE id = %s", d["run_id"]) if d["run_id"] else None
        if name == "trace":
            if not run or run["trace"] is None:
                raise Problem(404, "not_found", "трейса ещё нет: прогон не завершён")
            return run["trace"]
        v = db.one(c, "SELECT document FROM reports.document_version WHERE document_id = %s AND version = 1",
                   run["document_id"]) if run and run["document_id"] else None
        if v is None:
            raise Problem(404, "not_found", "документа нет: прогон не завершён или не удался")
        return v["document"]


async def draft_artifact(request: Request):
    p = await author(request)
    name = request.path_params["name"]
    if name not in ("document", "facts", "trace"):
        raise Problem(404, "not_found", "артефакты — document, facts, trace")
    return ok(await sync(_artifact, p, request.path_params["draft_id"], name))


def _page_png(p: auth.Principal, draft_id: str, n: str) -> bytes:
    try:
        n = int(n)
    except ValueError:
        raise Problem(404, "not_found", "листа нет") from None
    with db.pool().conn() as c:
        load_draft(p, draft_id, c)
        row = db.one(c, "SELECT png FROM reports.author_draft_page WHERE draft_id = %s AND n = %s", draft_id, n)
    if row is None:
        raise Problem(404, "not_found", "листа нет")
    return bytes(row["png"])


async def draft_page(request: Request):
    p = await author(request)
    png = await sync(_page_png, p, request.path_params["draft_id"], request.path_params["n"])
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})


# --- версии и публикация (R17–R21) ----------------------------------------------------------------------------

def version_status(v: dict, pk: dict | None) -> str:
    if pk and pk["version_id"] == v["id"]:
        return "published"
    return "previous" if v["published_at"] else "draft"


def _versions(p: auth.Principal, report: str) -> list[dict]:
    need_report(p, report)
    with db.pool().conn() as c:
        pk = db.one(c, "SELECT * FROM reports.package WHERE installation = %s AND report_id = %s",
                    p.installation, report)
        rows = db.all_(c, "SELECT id, number, hash, source, author, key_id, created_at, published_at, admission "
                          "FROM reports.package_version WHERE installation = %s AND report_id = %s ORDER BY number",
                       p.installation, report)
    return [{"version": v["number"], "hash": v["hash"], "status": version_status(v, pk), "source": v["source"],
             "author": v["author"], "key_id": v["key_id"], "created_at": _ts(v["created_at"]),
             "published_at": _ts(v["published_at"]), "checks": (v["admission"] or {}).get("checks")}
            for v in rows if p.may_source(v["source"])]


async def list_versions(request: Request):
    p = await author(request)
    return ok(await sync(_versions, p, request.path_params["report"]))


def _version_by_number(c, p: auth.Principal, report: str, n, pk: dict | None) -> dict:
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise Problem(422, "invalid_params", "version — номер версии") from None
    v = db.one(c, "SELECT * FROM reports.package_version WHERE installation = %s AND report_id = %s AND number = %s",
               p.installation, report, n)
    if v is None:
        if pk and 0 < n < pk["next_number"]:
            raise Problem(410, "gone", f"версия {n} удалена по сроку")
        raise Problem(404, "not_found", f"версии {n} нет")
    return v


def _files(p: auth.Principal, report: str, n: str) -> dict:
    need_report(p, report)
    with db.pool().conn() as c:
        pk = db.one(c, "SELECT * FROM reports.package WHERE installation = %s AND report_id = %s",
                    p.installation, report)
        if n == "published":
            if not pk or pk["version_id"] is None:
                raise Problem(404, "report_not_found", f"отчёт {report} не опубликован")
            v = db.one(c, "SELECT * FROM reports.package_version WHERE id = %s", pk["version_id"])
        else:
            v = _version_by_number(c, p, report, n, pk)
    if not p.may_source(v["source"] or (v["meta"] or {}).get("source")):
        raise Problem(403, "source_forbidden", "источник версии не открыт ключу автора")
    return {"report": report, "version": v["number"], "hash": v["hash"], "files": v["files"]}


async def version_files(request: Request):
    p = await author(request)
    pp = request.path_params
    return ok(await sync(_files, p, pp["report"], pp["n"]))


def embed_snippets(base: str, inst, report: str, params_schema: dict, document_id: str | None) -> dict:
    """Фрагменты встраивания по id отчёта, без номера версии (R18)."""
    props = (params_schema or {}).get("properties") or {}
    ctx = {}
    for k, s in props.items():
        s = s if isinstance(s, dict) else {}
        ctx[k] = s.get("default", (s.get("examples") or [f"<{k}>"])[0])
    ctx_js = json.dumps(ctx, ensure_ascii=False)
    lines = [f'<script type="module" src="{base}/widget/neral-report.js"></script>',
             f'<neral-report report="{report}" mode="inline" api="{base}" installation="{inst.id}"></neral-report>',
             "<script>",
             f'  const el = document.querySelector(\'neral-report[report="{report}"]\');']
    if inst.mode == "signed":
        lines += ["  // Токен встраивания выдаёт ваш сервер: JWS Ed25519 (kid из конфига инсталляции), claims —",
                  f'  // {{iss, aud: "reports", sub: <пользователь>, installation: "{inst.id}", roles: ["viewer"],',
                  f'  //   scope: {{<область данных пользователя>}}, reports: ["{report}"], exp: now + 15 мин}}',
                  "  el.tokenProvider = async () => (await fetch(\"/api/reports-token\")).text();"]
    lines += [f"  el.context = {ctx_js};   // параметры отчёта из фильтров дашборда", "</script>"]
    iframe = (f'<iframe src="{base}/embed/{report}?mode=inline&code=<код>" width="100%" height="900" '
              'style="border:0"></iframe>\n'
              "<!-- <код> — одноразовый код сеанса: ваш сервер получает его вызовом POST /v1/codes {kind: \"session\"} "
              "с токеном встраивания пользователя; контекст — postMessage {type: \"context\", payload} -->")
    return {"web_component": "\n".join(lines), "iframe": iframe,
            "link": f"{base}/r/{document_id}" if document_id else None}


def _publish(p: auth.Principal, report: str, body: dict, base: str) -> dict:
    need_report(p, report)
    need_right(p, "publish")
    inst = _inst(p)
    with db.pool().conn() as c:
        pk = lock_package(c, inst.id, report)
        if pk is None:
            raise Problem(404, "not_found", f"у отчёта {report} нет версий")
        if pk["owner"] != "author":
            raise Problem(409, "report_owned_by_directory", f"отчёт {report} ведёт каталог пакетов инсталляции")
        n = body.get("version")
        if n is None:
            row = db.one(c, "SELECT version AS number FROM reports.author_draft WHERE installation = %s AND report_id = %s "
                            "AND author = %s AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
                         inst.id, report, p.author["name"])
            if row is None:
                raise Problem(422, "invalid_params", "нужно version — номер версии")
            n = row["number"]
        v = _version_by_number(c, p, report, n, pk)
        if not p.may_source(v["source"]):
            raise Problem(403, "source_forbidden", "источник версии не открыт ключу автора")
        if v["admission"] is None:
            raise Problem(409, "draft_not_ready", f"у версии {v['number']} нет допуска: черновик не прошёл проверки "
                                                  "или lint")
        db.run(c, "UPDATE reports.package SET version_id = %s, published_at = now() WHERE installation = %s "
                  "AND report_id = %s", v["id"], inst.id, report)
        db.run(c, "UPDATE reports.package_version SET published_at = coalesce(published_at, now()) WHERE id = %s",
               v["id"])
        db.run(c, "INSERT INTO reports.author_event (installation, report, version, author, key_id, action) "
                  "VALUES (%s, %s, %s, %s, %s, 'publish')", inst.id, report, v["number"], p.author["name"],
               p.author["key_id"])
        doc = db.one(c, "SELECT d.id FROM reports.document d JOIN reports.run r ON r.id = d.run_id "
                        "WHERE d.installation = %s AND d.report_id = %s AND NOT d.draft "
                        "ORDER BY d.created_at DESC LIMIT 1", inst.id, report)
    return {"report": report, "version": v["number"], "hash": v["hash"],
            "embed": embed_snippets(base, inst, report, (v["meta"] or {}).get("params"), doc and doc["id"])}


async def publish(request: Request):
    p = await author(request)
    body = await body_json(request)
    return ok(await sync(_publish, p, request.path_params["report"], body, base_url(request)))


routes = [
    Route("/v1/author/whoami", whoami),
    Route("/v1/author/sources", list_sources),
    Route("/v1/author/sources/{name}/tables", list_tables),
    Route("/v1/author/sources/{name}/tables/{table}/profile", table_profile),
    Route("/v1/author/sources/{name}/tables/{table}", table_columns),
    Route("/v1/author/drafts", create_draft, methods=["POST"]),
    Route("/v1/author/drafts/{draft_id}/events", draft_events),
    Route("/v1/author/drafts/{draft_id}/artifacts/{name}", draft_artifact),
    Route("/v1/author/drafts/{draft_id}/pages/{n}.png", draft_page),
    Route("/v1/author/drafts/{draft_id}", get_draft),
    Route("/v1/author/reports/{report}/versions/{n}/files", version_files),
    Route("/v1/author/reports/{report}/versions", list_versions),
    Route("/v1/author/reports/{report}:publish", publish, methods=["POST"]),
]

