"""Исполнитель очереди (`reports-service worker`, R5, R8, R9, R26): задачи `sync`, проверки раскладки, описание
источника для автора, прогоны; отдельный поток — уборка черновиков автора по сроку (author-workspace R16).

Очередь — таблицы `reports.sync`, `reports.layout_check` и `reports.run`, выборка `FOR UPDATE SKIP LOCKED`, опрос раз в 1 с. Аренда
`lease_until` продлевается каждую треть срока; просроченная аренда — новая попытка с новым `attempt_id` (fencing
token), не больше 2 повторов. События, трейс, документ и итоговый статус пишет только текущая попытка.
Процесс `worker` — доверенная часть: держит переходник источника и ключ модели; код пакета исполняется в отдельном
процессе без секретов (механизм, `executor.py`).
"""

import gzip
import os
import signal
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path

import psycopg

from neral_reports import canon
from neral_reports import config as engine_config
from neral_reports.package import load_package, resolved
from neral_reports.run import (ERRORS, Hooks, RunError, finish_trace, new_trace, outcome_of, perform,
                               postgres_source)
from neral_reports.validate import validate

from . import artifacts, config, db, layout, sources
from .db import Jsonb
from .owners import lock_package

POLL_S = 1.0
MAX_ATTEMPTS = 3


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} worker[{threading.current_thread().name}] {msg}", flush=True)


def lease_s() -> float:
    return config.env_float("REPORTS_LEASE_S", 60)


class LeaseLost(Exception):
    """Аренду забрала другая попытка: эта ничего не сохраняет."""


class Cancelled(Exception):
    pass


class Lease:
    """Продление аренды строки `table` каждую треть срока, пока жива попытка."""

    def __init__(self, table: str, row_id: str, attempt_id):
        self.table, self.row_id, self.attempt_id = table, row_id, attempt_id
        self.lost = False
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True, name=f"lease-{row_id[:10]}")
        self._t.start()

    def _loop(self):
        period = max(lease_s() / 3, 0.2)
        while not self._stop.wait(period):
            try:
                with db.pool().conn() as c:
                    n = db.run(c, f"UPDATE reports.{self.table} SET lease_until = now() + make_interval(secs => %s) "
                                  "WHERE id = %s AND attempt_id = %s AND status = 'running'",
                               lease_s(), self.row_id, self.attempt_id)
                if n == 0:
                    self.lost = True
                    return
            except db.DbUnavailable as e:
                log(f"продление аренды {self.row_id}: {e}")

    def stop(self):
        self._stop.set()


# --- прогон ---------------------------------------------------------------------------------------------------

FENCE = "EXISTS (SELECT 1 FROM reports.run WHERE id = %s AND attempt_id = %s AND status = 'running')"


def add_event(c, run_id, attempt_id, event: str, data: dict) -> None:
    db.run(c, f"INSERT INTO reports.run_event (run_id, event, data) SELECT %s, %s, %s WHERE {FENCE}",
           run_id, event, Jsonb(data), run_id, attempt_id)


class RunHooks(Hooks):
    """Шаг прогона: проверка аренды и отмены, событие `step`, шаги в строке прогона."""

    def __init__(self, run_id, attempt_id, lease: Lease, tool_timeout: float):
        self.run_id, self.attempt_id, self.lease = run_id, attempt_id, lease
        self.tool_timeout = tool_timeout

    def step(self, name: str, n: int, total: int) -> None:
        if self.lease.lost:
            raise LeaseLost()
        with db.pool().conn() as c:
            row = db.one(c, "SELECT attempt_id, status, cancel_requested FROM reports.run WHERE id = %s", self.run_id)
            if row is None or row["attempt_id"] != self.attempt_id or row["status"] != "running":
                raise LeaseLost()
            if row["cancel_requested"]:
                raise Cancelled()
            data = {"name": name, "n": n, "total": total}
            add_event(c, self.run_id, self.attempt_id, "step", data)
            db.run(c, "UPDATE reports.run SET steps = steps || %s WHERE id = %s AND attempt_id = %s",
                   Jsonb([dict(data, at=time.time())]), self.run_id, self.attempt_id)

    def executor_stderr(self, text: str) -> None:
        if text.strip():
            log(f"прогон {self.run_id}: stderr исполнителя кода пакета (хвост {len(text)} симв.):\n{text}")


def claim_run(c) -> dict | None:
    return db.one(c, """
        WITH c AS (SELECT id FROM reports.run
                   WHERE (status = 'queued' OR (status = 'running' AND lease_until < now())) AND attempts < %s
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE reports.run r SET status = 'running', attempts = r.attempts + 1, attempt_id = gen_random_uuid(),
               lease_until = now() + make_interval(secs => %s), started_at = coalesce(r.started_at, now())
        FROM c WHERE r.id = c.id RETURNING r.*""", MAX_ATTEMPTS, lease_s())


def sweep_exhausted(c) -> None:
    """Прогон, чья третья попытка потеряла аренду, — `failed`."""
    rows = db.all_(c, """
        UPDATE reports.run SET status = 'failed', error_code = 'attempts_exhausted',
               error_message = 'исполнитель терял прогон 3 раза', finished_at = now(), lease_until = NULL
        WHERE id IN (SELECT id FROM reports.run WHERE status = 'running' AND lease_until < now() AND attempts >= %s
                     FOR UPDATE SKIP LOCKED) RETURNING id""", MAX_ATTEMPTS)
    for r in rows:
        db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'error', %s)", r["id"],
               Jsonb({"code": "attempts_exhausted", "message": "исполнитель терял прогон 3 раза"}))
        log(f"прогон {r['id']}: failed attempts_exhausted")


def _totals(trace: dict | None) -> tuple[dict, float | None]:
    t = (trace or {}).get("totals") or {}
    return ({"input": t.get("input_tokens", 0), "output": t.get("output_tokens", 0), "llm_calls": t.get("llm_calls", 0)},
            t.get("cost"))


def finish_failed(run, status: str, code: str | None, message: str, trace: dict | None) -> None:
    tokens, cost = _totals(trace)
    with db.pool().conn() as c:
        n = db.run(c, "UPDATE reports.run SET status = %s, error_code = %s, error_message = %s, trace = %s, "
                      "tokens = %s, cost = %s, finished_at = now(), lease_until = NULL "
                      "WHERE id = %s AND attempt_id = %s AND status = 'running'",
                   status, code, message[:2000] if message else None, Jsonb(trace) if trace else None,
                   Jsonb(tokens), cost, run["id"], run["attempt_id"])
        if n:
            if status == "cancelled":
                db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'status', %s)",
                       run["id"], Jsonb({"status": "cancelled"}))
            else:
                db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'error', %s)",
                       run["id"], Jsonb({"code": code, "message": message[:500]}))
    log(f"прогон {run['id']}: {status} {code or ''}" + ("" if n else " (попытка отстранена, не сохранено)"))


def finish_succeeded(run, result: dict, trace: dict, version_id: int, snap_bytes: int | None = None,
                     draft: dict | None = None) -> None:
    """Документ, слепок и `done`; у черновика автора — ещё листы, `lint` и допуск версии (R12, R17) в той же
    транзакции: `done` черновика означает готовый итог."""
    tokens, cost = _totals(trace)
    doc_id, snap_id = "d_" + uuid.uuid4().hex, "sn_" + uuid.uuid4().hex
    snap = result["snapshot"]
    data = gzip.compress(canon.dumps(snap).encode("utf-8"), mtime=0)
    is_draft = bool(run.get("draft"))
    with db.pool().conn() as c:
        n = db.run(c, "UPDATE reports.run SET status = 'succeeded', document_id = %s, trace = %s, tokens = %s, "
                      "cost = %s, snapshot_bytes = %s, finished_at = now(), lease_until = NULL "
                      "WHERE id = %s AND attempt_id = %s AND status = 'running'",
                   doc_id, Jsonb(trace), Jsonb(tokens), cost, snap_bytes, run["id"], run["attempt_id"])
        if n == 0:
            raise LeaseLost()
        db.run(c, "INSERT INTO reports.document (id, installation, report_id, slot, slot_key, sub, scope, context, "
                  "run_id, draft) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
               doc_id, run["installation"], run["report_id"], run["slot"], run["slot_key"], run["sub"],
               Jsonb(run["scope"]), Jsonb(run["context"]), run["id"], is_draft)
        db.run(c, "INSERT INTO reports.snapshot (id, document_id, content_hash, data) VALUES (%s, %s, %s, %s)",
               snap_id, doc_id, snap["snapshot_id"], data)
        db.run(c, "INSERT INTO reports.document_version (document_id, version, status, snapshot_id, "
                  "package_version_id, document, author) VALUES (%s, 1, 'generated', %s, %s, %s, %s)",
               doc_id, snap_id, version_id, Jsonb(result["document"]), run["sub"])
        if draft is not None:
            save_draft_result(c, run, version_id, draft, result)
        db.run(c, "INSERT INTO reports.run_event (run_id, event, data) VALUES (%s, 'done', %s)",
               run["id"], Jsonb({"document_id": doc_id, "version": 1}))
    log(f"прогон {run['id']}: succeeded, документ {doc_id}")


def save_draft_result(c, run, version_id: int, draft: dict, result: dict) -> None:
    lint, pngs = draft["lint"], draft["pages"]
    checks = {"ok": True, "failed": []}
    d = db.one(c, "UPDATE reports.author_draft SET lint = %s, pages = %s, checks = %s, facts = %s, rendered_at = now() "
                  "WHERE run_id = %s RETURNING id", Jsonb(lint), len(pngs), Jsonb(checks), Jsonb(result["facts"]),
               run["id"])
    if d is None:
        return
    db.run(c, "DELETE FROM reports.author_draft_page WHERE draft_id = %s", d["id"])
    for i, png in enumerate(pngs, 1):
        db.run(c, "INSERT INTO reports.author_draft_page (draft_id, n, png) VALUES (%s, %s, %s)", d["id"], i, png)
    if lint.get("ok") and not lint.get("error"):
        db.run(c, "UPDATE reports.package_version SET admission = %s WHERE id = %s AND admission IS NULL",
               Jsonb({"draft_id": d["id"], "run_id": run["id"], "checks": checks, "lint": lint,
                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}), version_id)


def render_draft(document: dict, pkg_dir: Path) -> dict:
    """PNG листов и `lint` черновика тем же `chrome-headless-shell`, что проверка раскладки (R12). Браузера нет —
    `lint: {error}` без листов: черновик готов, но без допуска к публикации."""
    from neral_reports.browser import BrowserUnavailable
    from neral_reports.lint import lint, png_pages
    from neral_reports.render import build_html
    with tempfile.TemporaryDirectory(prefix="nr-draft-") as tmp:
        html = Path(tmp) / "report.html"
        html.write_text(build_html(document, pkg_dir), encoding="utf-8")
        try:
            res = lint(html)
            png_pages(html, Path(tmp) / "pages")
        except BrowserUnavailable as e:
            return {"lint": {"ok": False, "error": {"code": e.code, "message": str(e)}}, "pages": []}
        except Exception as e:  # noqa: BLE001 — сбой браузера не роняет прогон: итог без листов
            return {"lint": {"ok": False, "error": {"code": "render_unavailable",
                                                   "message": f"{type(e).__name__}: {e}"[:500]}}, "pages": []}
        pages = sorted((Path(tmp) / "pages").glob("page-*.png"), key=lambda p: int(p.stem.split("-")[1]))
        pngs = [p.read_bytes() for p in pages]
    errors = [i for i in res["issues"] if i.get("severity") == "error"]
    warnings = [i for i in res["issues"] if i.get("severity") != "error"]
    return {"lint": {"ok": not errors, "issues": errors, "warnings": warnings}, "pages": pngs}


def run_source(inst, version_id: int, rep: dict) -> tuple[str, dict]:
    """Источник прогона — записанный в версии пакета (`meta.source`); старые версии — по пакету."""
    with db.pool().conn() as c:
        meta = db.one(c, "SELECT meta FROM reports.package_version WHERE id = %s", version_id)["meta"] or {}
    name = meta.get("source")
    if name and name in (inst.sources or {}):
        return name, inst.sources[name]
    return sources.pick(inst, rep)


def save_draft_checks(run, result: dict) -> None:
    """Проверки черновика не пройдены: итог и факты — в черновик автора (R12), прогон — `failed`."""
    with db.pool().conn() as c:
        db.run(c, "UPDATE reports.author_draft SET checks = %s, facts = %s WHERE run_id = %s",
               Jsonb({"ok": False, "failed": result["checks"]}), Jsonb(result["facts"]), run["id"])


def process_run(run: dict) -> None:
    run_id, att = run["id"], run["attempt_id"]
    log(f"прогон {run_id}: попытка {run['attempts']}")
    lease = Lease("run", run_id, att)
    trace = None
    try:
        with db.pool().conn() as c:
            add_event(c, run_id, att, "status", {"status": "running", "attempt": run["attempts"]})
        inst = config.installation(run["installation"])
        if inst is None:
            raise RunError("installation_missing", f"инсталляции {run['installation']} нет в конфиге")
        pkg_dir = artifacts.extract(run["package_version_id"])
        pkg = load_package(pkg_dir)
        rep = resolved(pkg)
        params, scope = run["params"], run["scope"]
        trace = new_trace(run_id, rep, pkg.hash(), params, scope)
        trace["attempt"] = run["attempts"]
        src_name, src_conf = run_source(inst, run["package_version_id"], rep)
        try:
            for w in sources.check_role(src_name, src_conf):
                log(w)
        except psycopg.Error as e:
            raise RunError("source_error", f"источник {src_name} недоступен: {type(e).__name__}") from None
        dsn = sources.dsn_of(src_name, src_conf)
        try:
            cfg = engine_config.Config(dict(os.environ))
        except engine_config.ConfigError as e:
            raise RunError("config_missing", str(e)) from None
        hooks = RunHooks(run_id, att, lease, inst.tool_timeout_s)
        result = perform(pkg, rep, cfg, params, scope,
                         lambda: postgres_source(pkg, rep, dsn, src_conf, scope), run_id, trace, hooks=hooks)
        snap_bytes = len(canon.dumps(result["snapshot"]).encode("utf-8"))
        with db.pool().conn() as c:
            db.run(c, "UPDATE reports.run SET snapshot_bytes = %s WHERE id = %s AND attempt_id = %s",
                   snap_bytes, run_id, att)
        limit = inst.limit("snapshot_max_bytes")
        if limit is not None and snap_bytes > int(limit):
            raise RunError("snapshot_too_large", f"слепок прогона {snap_bytes} байт больше предела {int(limit)} "
                                                 "(limits.snapshot_max_bytes): агрегируйте данные в витрине")
        if result["checks"]:
            if run.get("draft"):
                save_draft_checks(run, result)
            raise RunError("checks_failed", f"проверки не пройдены: {len(result['checks'])}")
        draft = render_draft(result["document"], pkg_dir) if run.get("draft") else None
        trace["outcome"] = {"status": "succeeded", "code": None}
        finish_trace(trace)
        if lease.lost:
            raise LeaseLost()
        finish_succeeded(run, result, trace, run["package_version_id"], snap_bytes, draft)
    except LeaseLost:
        log(f"прогон {run_id}: аренда потеряна, попытка {run['attempts']} ничего не сохраняет")
    except Cancelled:
        if trace is not None:
            trace["outcome"] = {"status": "cancelled", "code": "cancelled"}
            finish_trace(trace)
        finish_failed(run, "cancelled", "cancelled", "прогон отменён", trace)
    except (sources.SourceUnsafe, sources.SourceConfigError) + ERRORS as e:
        code, message = outcome_of(e)
        if trace is not None:
            trace["outcome"] = {"status": "failed", "code": code, "message": message}
            finish_trace(trace)
        finish_failed(run, "failed", code, message, trace)
    except Exception as e:  # noqa: BLE001 — сбой сервиса: прогон failed, подробности — в журнал worker
        log(f"прогон {run_id}: внутренняя ошибка {type(e).__name__}: {e}\n{traceback.format_exc()[-3000:]}")
        if trace is not None:
            trace["outcome"] = {"status": "failed", "code": "internal_error", "message": type(e).__name__}
            finish_trace(trace)
        finish_failed(run, "failed", "internal_error", f"внутренняя ошибка сервиса: {type(e).__name__}", trace)
    finally:
        lease.stop()


# --- sync -----------------------------------------------------------------------------------------------------

def claim_sync(c) -> dict | None:
    return db.one(c, """
        WITH c AS (SELECT id FROM reports.sync
                   WHERE status = 'queued' OR (status = 'running' AND lease_until < now())
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE reports.sync s SET status = 'running', attempts = s.attempts + 1, attempt_id = gen_random_uuid(),
               lease_until = now() + make_interval(secs => %s), started_at = coalesce(s.started_at, now())
        FROM c WHERE s.id = c.id RETURNING s.*""", lease_s())


def _errors(items) -> list[dict]:
    return [{"code": e.get("code"), "file": e.get("file"), "path": e.get("path"), "message": e.get("message")}
            for e in items]


def sync_package(inst, d: Path, checked: dict, seen: set) -> dict:
    entry = {"dir": d.name, "report": d.name, "status": "error", "errors": []}
    v = validate(d)
    pkg = load_package(d)
    rid = (pkg.report or {}).get("id") or d.name
    entry["report"] = rid
    if not v["ok"]:
        entry["errors"] = _errors(v["errors"])
        return entry
    if rid in seen:
        entry["errors"] = [{"code": "duplicate_report", "message": f"пакет {rid} уже есть в другом каталоге"}]
        return entry
    seen.add(rid)
    rep = pkg.report
    try:
        src_name, src_conf = sources.pick(inst, rep)
        if src_name not in checked:
            try:
                checked[src_name] = (None, sources.check_role(src_name, src_conf))
            except (sources.SourceUnsafe, sources.SourceConfigError) as e:
                checked[src_name] = ({"code": e.code, "message": str(e)}, [])
            except psycopg.Error as e:
                checked[src_name] = ({"code": "source_error",
                                      "message": f"источник {src_name} недоступен: {type(e).__name__}"}, [])
        err, warnings = checked[src_name]
        if err:
            entry["errors"] = [err]
            return entry
        entry["warnings"] = warnings
    except sources.SourceConfigError as e:
        entry["errors"] = [{"code": e.code, "message": str(e)}]
        return entry
    h = pkg.hash()
    r = resolved(pkg)
    meta = {"title": rep.get("title"), "format_version": str(rep.get("format_version")),
            "public": bool(rep.get("public", False)), "source": src_name,
            "params": rep.get("params") or {}, "scope": r.get("scope") or {}}
    files = artifacts.read_files(d)
    with db.pool().conn() as c:
        pk = lock_package(c, inst.id, rid, "directory")            # один владелец отчёта (R19, R19a)
        if pk["owner"] != "directory":
            entry["errors"] = [{"code": "report_owned_by_author",
                                "message": f"отчёт {rid} ведёт автор: пакет каталога не публикуется"}]
            return entry
        row = db.one(c, "INSERT INTO reports.package_version (installation, report_id, hash, meta, files, number, "
                        "source) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (installation, report_id, hash) "
                        "DO NOTHING RETURNING id", inst.id, rid, h, Jsonb(meta), Jsonb(files), pk["next_number"],
                     src_name)
        if row:
            db.run(c, "UPDATE reports.package SET next_number = next_number + 1 WHERE installation = %s "
                      "AND report_id = %s", inst.id, rid)
        vid = row["id"] if row else db.one(c, "SELECT id FROM reports.package_version WHERE installation = %s AND "
                                              "report_id = %s AND hash = %s", inst.id, rid, h)["id"]
        db.run(c, "UPDATE reports.package SET version_id = %s, published_at = CASE WHEN version_id = %s "
                  "THEN published_at ELSE now() END WHERE installation = %s AND report_id = %s",
               vid, vid, inst.id, rid)
        db.run(c, "UPDATE reports.package_version SET published_at = coalesce(published_at, now()) WHERE id = %s",
               vid)
    entry.update(status="unchanged" if pk["version_id"] == vid else "published", hash=h, errors=[])
    return entry


def process_sync(task: dict) -> None:
    sid, att = task["id"], task["attempt_id"]
    log(f"sync {sid}: инсталляция {task['installation']}")
    lease = Lease("sync", sid, att)
    try:
        inst = config.installation(task["installation"])
        if inst is None:
            raise config.ConfigError(f"инсталляции {task['installation']} нет в конфиге")
        root = Path(inst.packages_dir)
        if not root.is_dir():
            raise config.ConfigError(f"каталога пакетов {inst.packages_dir} нет")
        checked, seen, packages = {}, set(), []
        for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            try:
                packages.append(sync_package(inst, d, checked, seen))
            except Exception as e:  # noqa: BLE001 — сбой на одном пакете не останавливает остальные
                packages.append({"dir": d.name, "report": d.name, "status": "error",
                                 "errors": [{"code": "internal_error", "message": f"{type(e).__name__}: {e}"}]})
        result = {"installation": inst.id, "packages": packages,
                  "published": sum(p["status"] == "published" for p in packages),
                  "unchanged": sum(p["status"] == "unchanged" for p in packages),
                  "failed": sum(p["status"] == "error" for p in packages)}
        status = "succeeded"
    except Exception as e:  # noqa: BLE001
        result, status = {"error": {"code": "sync_error", "message": f"{type(e).__name__}: {e}"}}, "failed"
    finally:
        lease.stop()
    with db.pool().conn() as c:
        db.run(c, "UPDATE reports.sync SET status = %s, result = %s, finished_at = now(), lease_until = NULL "
                  "WHERE id = %s AND attempt_id = %s AND status = 'running'", status, Jsonb(result), sid, att)
    log(f"sync {sid}: {status}")


# --- проверка раскладки правки (R26) ---------------------------------------------------------------------------

def claim_layout(c) -> dict | None:
    return db.one(c, """
        WITH c AS (SELECT id FROM reports.layout_check
                   WHERE (status = 'queued' OR (status = 'running' AND lease_until < now())) AND attempts < %s
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE reports.layout_check l SET status = 'running', attempts = l.attempts + 1,
               attempt_id = gen_random_uuid(), lease_until = now() + make_interval(secs => %s)
        FROM c WHERE l.id = c.id RETURNING l.*""", MAX_ATTEMPTS, lease_s())


def process_layout(task: dict) -> None:
    lid, att = task["id"], task["attempt_id"]
    lease = Lease("layout_check", lid, att)
    try:
        pkg_dir = artifacts.extract(task["package_version_id"])
        result, status = {"issues": layout.check(task["document"], pkg_dir, task["blocks"])}, "succeeded"
    except Exception as e:  # noqa: BLE001
        result, status = {"error": {"code": "layout_unavailable", "message": f"{type(e).__name__}: {e}"}}, "failed"
    finally:
        lease.stop()
    with db.pool().conn() as c:
        db.run(c, "UPDATE reports.layout_check SET status = %s, result = %s, finished_at = now(), lease_until = NULL "
                  "WHERE id = %s AND attempt_id = %s AND status = 'running'", status, Jsonb(result), lid, att)
    log(f"раскладка {lid}: {status}, нарушений {len(result.get('issues', []))}")


# --- описание источника для автора (author-workspace R3, R29) -------------------------------------------------

def claim_source_query(c) -> dict | None:
    return db.one(c, """
        WITH c AS (SELECT id FROM reports.source_query
                   WHERE (status = 'queued' OR (status = 'running' AND lease_until < now())) AND attempts < %s
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE reports.source_query q SET status = 'running', attempts = q.attempts + 1,
               attempt_id = gen_random_uuid(), lease_until = now() + make_interval(secs => %s)
        FROM c WHERE q.id = c.id RETURNING q.*""", MAX_ATTEMPTS, lease_s())


def process_source_query(task: dict) -> None:
    qid, att = task["id"], task["attempt_id"]
    try:
        inst = config.installation(task["installation"])
        conf = (inst.sources or {}).get(task["source"]) if inst else None
        if conf is None:
            raise sources.NotFound(f"источника {task['source']} нет")
        result = sources.describe(task["source"], conf, task["kind"], task["args"], task["scope"])
        status = "succeeded"
    except (sources.NotFound, sources.SourceConfigError) as e:
        result, status = {"error": {"code": e.code, "message": str(e)}}, "failed"
    except psycopg.Error as e:
        result, status = {"error": {"code": "source_error",
                                    "message": f"источник {task['source']}: {type(e).__name__}"}}, "failed"
    except Exception as e:  # noqa: BLE001
        log(f"источник {qid}: {type(e).__name__}: {e}")
        result, status = {"error": {"code": "internal_error", "message": type(e).__name__}}, "failed"
    with db.pool().conn() as c:
        db.run(c, "UPDATE reports.source_query SET status = %s, result = %s, finished_at = now(), lease_until = NULL "
                  "WHERE id = %s AND attempt_id = %s AND status = 'running'", status, Jsonb(result), qid, att)


# --- уборка черновиков автора (author-workspace R16, R19a) ------------------------------------------------------

def expire_draft(inst_id: str, draft_id: str, report: str) -> None:
    """Черновик старше срока: документ, слепки, листы и прогон удаляются, строка остаётся с `deleted_at` (410);
    версия, ни разу не бывшая боевой и без живых черновиков, — тоже; отчёт без версий и публикаций — освобождается."""
    with db.pool().conn() as c:
        pk = lock_package(c, inst_id, report)
        d = db.one(c, "SELECT * FROM reports.author_draft WHERE id = %s AND deleted_at IS NULL FOR UPDATE", draft_id)
        if d is None:
            return
        run = db.one(c, "SELECT status, document_id FROM reports.run WHERE id = %s", d["run_id"]) if d["run_id"] \
            else None
        if run and run["status"] in ("queued", "running"):
            return                                                      # прогон ещё идёт — в следующий раз
        if run and run["document_id"]:
            db.run(c, "DELETE FROM reports.document WHERE id = %s", run["document_id"])
        db.run(c, "DELETE FROM reports.author_draft_page WHERE draft_id = %s", draft_id)
        if d["run_id"]:
            db.run(c, "DELETE FROM reports.run WHERE id = %s", d["run_id"])
        db.run(c, "UPDATE reports.author_draft SET deleted_at = now(), run_id = NULL, facts = NULL WHERE id = %s",
               draft_id)
        db.run(c, "INSERT INTO reports.author_event (installation, report, version, author, key_id, draft_id, action) "
                  "VALUES (%s, %s, %s, %s, %s, %s, 'expire')", inst_id, report, d["version"], d["author"],
               d["key_id"], draft_id)
        v = db.one(c, "SELECT id, published_at FROM reports.package_version WHERE id = %s", d["version_id"]) \
            if d["version_id"] else None
        if (v and v["published_at"] is None and pk and pk["version_id"] != v["id"]
                and not db.one(c, "SELECT 1 AS x FROM reports.author_draft WHERE version_id = %s AND deleted_at IS NULL",
                               v["id"])
                and not db.one(c, "SELECT 1 AS x FROM reports.run WHERE package_version_id = %s", v["id"])):
            db.run(c, "DELETE FROM reports.layout_check WHERE package_version_id = %s", v["id"])
            db.run(c, "DELETE FROM reports.package_version WHERE id = %s", v["id"])
        if pk and pk["version_id"] is None and not db.one(
                c, "SELECT 1 AS x FROM reports.package_version WHERE installation = %s AND report_id = %s", inst_id,
                report):
            db.run(c, "DELETE FROM reports.package WHERE installation = %s AND report_id = %s", inst_id, report)
    log(f"черновик {draft_id}: удалён по сроку")


def cleanup(inst) -> None:
    ttl_s = float(inst.drafts_ttl_days if inst.drafts_ttl_days is not None else 30) * 86400
    with db.pool().conn() as c:
        rows = db.all_(c, "SELECT id, report_id FROM reports.author_draft WHERE installation = %s AND deleted_at IS NULL "
                          "AND created_at < now() - make_interval(secs => %s) ORDER BY created_at LIMIT 200",
                       inst.id, ttl_s)
    for r in rows:
        try:
            expire_draft(inst.id, r["id"], r["report_id"])
        except Exception as e:  # noqa: BLE001 — один черновик не останавливает уборку
            log(f"уборка черновика {r['id']}: {type(e).__name__}: {e}")


def cleanup_loop(stop: threading.Event) -> None:
    """Уборка при запуске и затем раз в `drafts_cleanup_interval_s` (наименьший среди инсталляций)."""
    while not stop.is_set():
        interval = 3600.0
        try:
            for inst in config.installations():
                interval = min(interval, float(inst.drafts_cleanup_interval_s or 3600))
                cleanup(inst)
        except Exception as e:  # noqa: BLE001
            log(f"уборка черновиков: {type(e).__name__}: {e}")
        stop.wait(max(interval, 1.0))


# --- цикл -----------------------------------------------------------------------------------------------------

def loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            with db.pool().conn() as c:
                sweep_exhausted(c)
                task = claim_sync(c)
            if task:
                process_sync(task)
                continue
            with db.pool().conn() as c:
                check = claim_layout(c)
            if check:
                process_layout(check)
                continue
            with db.pool().conn() as c:
                q = claim_source_query(c)
            if q:
                process_source_query(q)
                continue
            with db.pool().conn() as c:
                run = claim_run(c)
            if run:
                process_run(run)
                continue
        except db.DbUnavailable as e:
            log(str(e))
        except Exception as e:  # noqa: BLE001 — цикл исполнителя не падает от одной задачи
            log(f"сбой цикла: {type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}")
        stop.wait(POLL_S)


def main() -> int:
    n = config.env_int("REPORTS_WORKERS", 2)
    stop = threading.Event()
    threads = [threading.Thread(target=loop, args=(stop,), name=f"w{i + 1}", daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    threading.Thread(target=cleanup_loop, args=(stop,), name="cleanup", daemon=True).start()
    log(f"запущено исполнителей: {n}, аренда {lease_s():g} с")
    # docker stop шлёт SIGTERM: новые задачи не берутся; незавершённые вернутся в очередь по истечении аренды
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    # Конфиг читается на каждом обращении (config.py): SIGHUP только не должен завершать процесс (R7)
    signal.signal(signal.SIGHUP, lambda *_: log("SIGHUP: конфиг инсталляций читается на каждом обращении"))
    from .cli import HEARTBEAT
    try:
        while not stop.is_set() and any(t.is_alive() for t in threads):
            Path(HEARTBEAT).touch()
            time.sleep(1)
    except KeyboardInterrupt:
        stop.set()
    return 0
