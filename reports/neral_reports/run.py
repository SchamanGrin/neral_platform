"""Прогон отчёта (R5, R8–R11, R22–R26): prepare → agent → write → check → документ; `replay` — по слепку.

Ошибки прогона — коды раздела 3 спеки; при подмене данных во время прогона (`consistency_lost`) прогон повторяется
целиком, не больше 2 раз. Частичный прогон документа не создаёт; трейс пишется всегда.
"""

import datetime as dt
import json
import re
import time
import uuid
from decimal import Decimal
from pathlib import Path

import jsonschema

from . import adapter, calc, canon, checks as checks_mod, config, document, fmt, sqlbuild, stdtools, writeschema
from .executor import Runner, ToolTimeout
from .llm import Client, LLMError, LLMTruncated, LoopGuard
from .package import load_package, resolved
from .validate import validate
from .yamlio import load

_TPL = re.compile(r"\$\{params\.([A-Za-z_][A-Za-z0-9_]*)\}")
FATAL = (adapter.SourceError, adapter.ConsistencyLost, adapter.SnapshotMiss, ToolTimeout)
SEMCONV = "1.37.0"


class RunError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class ToolFailure(Exception):
    pass


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _subst(v, params):
    if isinstance(v, str):
        m = _TPL.fullmatch(v)
        if m:
            return params.get(m.group(1))
        return _TPL.sub(lambda m: str(params.get(m.group(1), "")), v)
    if isinstance(v, dict):
        return {k: _subst(x, params) for k, x in v.items()}
    if isinstance(v, list):
        return [_subst(x, params) for x in v]
    return v


def _has_digits(v) -> bool:
    return isinstance(v, str) and bool(re.search(r"\d", v))


class Attempt:
    """Одна попытка прогона: источник, исполнитель кода пакета, реестр фактов и таблиц."""

    def __init__(self, ctx, n: int):
        self.ctx = ctx
        self.n = n
        self.facts: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.tables: dict[str, dict] = {}
        self.fatal = None
        self.runner = None
        self.identities: list[dict] = []

    # --- данные --------------------------------------------------------------------------------------------

    def _rows(self, name, text, params, param_names):
        try:
            return self.ctx.source.query(name, text, params, param_names)
        except FATAL as e:
            self.fatal = e
            raise

    def query_named(self, name: str, params: dict):
        q = self.ctx.pkg.queries.get(name)
        if q is None:
            raise ToolFailure(f"запроса {name} нет в queries.sql")
        return self._rows(name, q.text, {**params, **self.ctx.scope}, q.params)

    def query_metric(self, metric, by, filters, period_col, cur, prev, periods=True):
        b = sqlbuild.build(self.ctx.pkg.dataset, metric, by, filters, period_col, periods=periods,
                           scope_params=list(self.ctx.scope))
        params = dict(self.ctx.scope)
        params.update({f"f_{k}": v for k, v in (filters or {}).items()})
        params.update({"p_current": cur, "p_previous": prev})
        return self._rows(b["name"], b["text"], params, b["params"])

    def on_query(self, m: dict):
        try:
            if m["kind"] == "query":
                return self.query_named(m["name"], m.get("params") or {})
            return self.query_metric(m["metric"], m.get("by") or [], m.get("filters") or {}, None,
                                     None, None, periods=False)
        except sqlbuild.BuildError as e:
            raise ToolFailure(str(e)) from None

    # --- тулы ----------------------------------------------------------------------------------------------

    def call(self, tool: str, args: dict, alias: str | None, step: dict) -> list[dict]:
        t0 = time.monotonic()
        rec = {"tool": tool, "args": args, "fact_ids": [], "ms": 0, "error": None, "gen_ai.tool.name": tool}
        step["tool_calls"].append(rec)
        try:
            if tool in calc.TOOLS:
                res = self._std(tool, args)
                items, tables = res.items, res.tables
            elif self.runner is not None and tool in self.runner.loaded.get("tools", {}):
                m = self.runner.call(tool, args, self.on_query)
                if self.fatal:
                    raise self.fatal
                if m["op"] != "result":
                    raise ToolFailure(m.get("message", "ошибка тула"))
                items, tables = m["facts"], m["tables"]
            else:
                raise ToolFailure(f"тул {tool} не найден")
            out = self._register(tool, args, alias, items, tables)
            rec["fact_ids"] = [f["id"] for f in out]
            return out
        except FATAL:
            raise
        except (ToolFailure, calc.ToolError, sqlbuild.BuildError, KeyError, TypeError, ValueError,
                ArithmeticError) as e:
            rec["error"] = str(e)
            raise ToolFailure(f"тул {tool}: {e}") from None
        finally:
            rec["ms"] = int((time.monotonic() - t0) * 1000)

    def _std(self, tool, args):
        v = jsonschema.Draft202012Validator(stdtools.SCHEMAS[tool])
        errs = [e.message for e in v.iter_errors(args)]
        if errs:
            raise ToolFailure("; ".join(errs))
        ds = self.ctx.pkg.dataset
        metric = args.get("metric")
        period_col = args.get("period_col") or ds.get("period") or "period"
        value_col = args.get("value_col") or metric or "value"
        m = next((x for x in ds.get("metrics", []) if x.get("name") == (metric or value_col)), {})
        if "query" in args:
            rows = self.query_named(args["query"], args.get("args") or {})
        elif metric:
            by = args.get("by") or []
            rows = self.query_metric(metric, [by] if isinstance(by, str) else by, args.get("filters") or {},
                                     args.get("period_col"), args.get("current"), args.get("previous"),
                                     periods=tool != "trend")
        else:
            raise ToolFailure("нужен query или metric")
        decoded = [{k: canon.decode(x) for k, x in r.items()} for r in rows]
        meta = {"period_col": period_col, "value_col": value_col,
                "unit": {"unit": m.get("unit"), "format": m.get("format") or {}},
                "tolerance": float(self.ctx.rep["checks"].get("identity_tolerance", 1e-9))}
        res = calc.TOOLS[tool](decoded, args, meta)
        if tool == "decompose" and args.get("method") == "additive":
            d = next((f["value"] for f in res.items if f["key"] == "delta"), None)
            s = sum(Decimal(str(f["value"])) for f in res.items if f["key"].startswith("contrib."))
            if d is not None:
                self.identities.append({"ref": tool, "sum": float(s), "delta": float(d),
                                        "tol": meta["tolerance"] * max(1.0, abs(float(d)))})
        return res

    def _fact(self, tool, args, alias, key, value, unit=None, fmt=None, table=False) -> dict:
        if isinstance(value, str) and len(value) > self.ctx.cfg.max_fact_text:
            raise ToolFailure(f"строковый факт {key} длиннее {self.ctx.cfg.max_fact_text} символов")
        fid = "f_" + canon.sha256({"tool": tool, "params": args, "key": key})[:12]
        f = {"id": fid, "key": key, "ref": f"{alias}.{key}" if alias else None, "value": value, "unit": unit,
             "format": fmt or {}, "source": {"tool": tool, "params": args}, "snapshot_id": None}
        if table:
            f["table"] = True
        return f

    def _register(self, tool, args, alias, items, tables) -> list[dict]:
        out = []
        for it in items:
            out.append(self._fact(tool, args, alias, it["key"], it["value"], it.get("unit"), it.get("format")))
        for t in tables or []:
            out += self._table(tool, args, alias, t)
        res = []
        for f in out:
            if f["id"] in self.by_id:
                res.append(self.by_id[f["id"]])
                continue
            self.by_id[f["id"]] = f
            self.facts.append(f)
            res.append(f)
        return res

    def _table(self, tool, args, alias, t) -> list[dict]:
        rows, key, name = t["rows"], t.get("key"), t.get("name") or "table"
        cols = list(rows[0]) if rows else []
        numeric = any(isinstance(v, (int, float)) and not isinstance(v, bool) for r in rows for v in r.values())
        if numeric and not key:
            raise ToolFailure(f"таблица {name}: есть числовые ячейки, а ключ строки (key=[…]) не задан "
                              "(table_key_missing)")
        key = key or []
        for k in key:
            if k not in cols:
                raise ToolFailure(f"таблица {name}: столбца ключа {k} нет")
        seen, facts, out_rows = set(), [], []
        for r in rows:
            kv = tuple(str(r.get(k)) for k in key)
            if key and kv in seen:
                raise ToolFailure(f"таблица {name}: ключ {'|'.join(kv)} повторяется (table_key_duplicate)")
            seen.add(kv)
            cells = []
            for c in cols:
                v = r.get(c)
                if c not in key and _has_digits(v):
                    raise ToolFailure(f"таблица {name}: в строковой ячейке {c} есть цифры вне ключа — число строкой "
                                      "(table_number_as_text)")
                if isinstance(v, (int, float)) and not isinstance(v, bool) and c not in key:
                    f = self._fact(tool, args, alias, f"{name}.{c}.{'|'.join(kv)}", v, table=True)
                    facts.append(f)
                    cells.append({"col": c, "value": v, "text": fmt.fact(f), "fact_id": f["id"]})
                else:
                    cells.append({"col": c, "text": "" if v is None else str(v)})
            out_rows.append({"key": list(kv), "cells": cells})
        if alias and alias not in self.tables:
            self.tables[alias] = {"name": name, "columns": cols, "key": key, "rows": out_rows,
                                  "plain": [dict(r) for r in rows]}
        return facts

    def model_facts(self) -> list[dict]:
        return [{"id": f["id"], "ref": f["ref"], "key": f["key"], "value": f["value"], "unit": f["unit"]}
                for f in self.facts if not f.get("table")]


class Hooks:
    """Наблюдатель прогона (сервис): начало шага — событие и точка отмены; исключение из `step` прерывает прогон."""

    tool_timeout: float | None = None

    def step(self, name: str, n: int, total: int) -> None:
        pass

    def executor_stderr(self, text: str) -> None:
        """Последние 64 КиБ stderr исполнителя кода пакета (журнал сервиса)."""


class Context:
    def __init__(self, pkg, rep, cfg, params, scope, source, run_id, trace, out_dir, hooks=None):
        self.pkg, self.rep, self.cfg = pkg, rep, cfg
        self.params, self.scope = params, scope
        self.source = source
        self.run_id = run_id
        self.trace = trace
        self.out_dir = out_dir
        self.hooks = hooks or Hooks()


def _tools_for_model(rep, runner) -> list[dict]:
    out = []
    custom = (runner.loaded.get("tools") if runner else {}) or {}
    for name in rep.get("tools", []):
        if name in stdtools.SCHEMAS:
            out.append({"type": "function", "function": {"name": name, "description": stdtools.DESCRIPTIONS[name],
                                                          "parameters": stdtools.SCHEMAS[name]}})
        elif name in custom:
            out.append({"type": "function", "function": custom[name]})
    return out


def _system(pkg, rep) -> str:
    return (f"{pkg.methodology.strip()}\n\n"
            "Правила механизма отчёта:\n"
            "- Все числа посчитаны кодом и даны тебе как факты с id. Числа в тексте пиши только ссылками {{fact_id}}; "
            "своих чисел не придумывай и не пересчитывай.\n"
            "- SQL не пишешь: дополнительные срезы — только вызовами разрешённых тулов.\n"
            "- Причинные формулировки — только для утверждений причинного типа.\n"
            "- Подписи корзин и перечней (например, «>=50%») — значения полей таблицы утверждений; в текст их не "
            "переносить, долю в тексте — только ссылкой на её факт.")


def _base_body(rep, run_id) -> dict:
    m = rep["model"]
    body = {"model": m["id"], "provider": m.get("provider"), "temperature": m.get("temperature", 0),
            "session_id": run_id}
    # Необязательные параметры — только если заданы пакетом: при require_parameters провайдеры без их поддержки
    # отсекаются маршрутизацией. Несколько вызовов тулов в одном ответе цикл и так выполняет по порядку.
    for k in ("seed", "parallel_tool_calls"):
        if k in m:
            body[k] = m[k]
    if m.get("max_tokens"):
        body["max_tokens"] = m["max_tokens"]
    return body


def _attempt(ctx: Context, att: Attempt):
    rep, pkg, trace = ctx.rep, ctx.pkg, ctx.trace
    steps = []
    trace["steps"] = steps

    plan = ["prepare"] + (["agent"] if "agent" in rep["steps"] else []) + ["write"]

    def step(name):
        ctx.hooks.step(name, plan.index(name) + 1, len(plan))
        s = {"name": name, "attempt": att.n, "started_at": _now(), "ms": 0, "llm_calls": [], "tool_calls": []}
        s["_t0"] = time.monotonic()
        steps.append(s)
        return s

    def done(s):
        s["ms"] = int((time.monotonic() - s.pop("_t0")) * 1000)

    info = ctx.source.open()
    if pkg.tools_py:
        att.runner = Runner(pkg.dir, ctx.hooks.tool_timeout)
    try:
        # prepare
        s = step("prepare")
        for p in rep.get("prepare", []):
            args = _subst(p["args"], ctx.params)
            try:
                att.call(p["tool"], args, p["as"], s)
            except ToolFailure as e:
                raise RunError("tool_error", f"расчёт {p['as']}: {e}") from None
        done(s)

        cur_step = {"s": None}
        client = Client(ctx.cfg, rep.get("gateway_key") or rep["id"], ctx.run_id, ctx.cfg.max_llm_calls,
                        lambda rec: cur_step["s"]["llm_calls"].append(rec))
        tools = _tools_for_model(rep, att.runner)
        allowed = {t["function"]["name"] for t in tools}
        ds = pkg.dataset
        context = {"report": rep["title"], "params": ctx.params,
                   "dataset": {"ai_context": ds.get("ai_context"),
                               "metrics": [{k: m.get(k) for k in ("name", "label", "unit", "description")}
                                           for m in ds.get("metrics", [])]}}
        messages = [{"role": "system", "content": _system(pkg, rep)},
                    {"role": "user", "content": "Контекст отчёта: " + json.dumps(context, ensure_ascii=False)
                     + "\nФакты обязательных расчётов (F0): "
                     + json.dumps({"facts": att.model_facts()}, ensure_ascii=False)
                     + "\nЕсли нужны дополнительные срезы — вызови тулы; когда данных достаточно — ответь кратко "
                       "без вызова тулов."}]

        # agent
        if "agent" in rep["steps"]:
            s = step("agent")
            cur_step["s"] = s
            while True:
                body = dict(_base_body(rep, ctx.run_id), messages=messages, tools=tools)
                resp = client.chat(body, "agent")
                msg = resp["message"]
                calls = msg.get("tool_calls") or []
                messages.append({"role": "assistant", "content": msg.get("content"),
                                 **({"tool_calls": calls} if calls else {})})
                if not calls:
                    break
                for tc in calls:
                    fn = tc.get("function") or {}
                    name = fn.get("name")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                        if name not in allowed:
                            raise ToolFailure(f"тул {name} не разрешён этому отчёту")
                        fs = att.call(name, args, None, s)
                        content = {"facts": [{"id": f["id"], "ref": f["ref"], "key": f["key"], "value": f["value"],
                                              "unit": f["unit"]} for f in fs if not f.get("table")]}
                    except ToolFailure as e:
                        content = {"error": str(e)}
                    except ValueError as e:
                        content = {"error": f"аргументы не JSON: {e}"}
                    messages.append({"role": "tool", "tool_call_id": tc.get("id"),
                                     "content": json.dumps(content, ensure_ascii=False)})
            done(s)

        # write + check
        claims_def = rep["claims"]
        text_slots = [sec["slot"] for sec in rep["layout"]["sections"]
                      if any(b.get("type") == "text" for b in sec.get("blocks", []))]
        required = [sec["slot"] for sec in rep["layout"]["sections"] if sec.get("required") and sec["slot"] in text_slots]
        wschema = writeschema.build(claims_def, text_slots)
        guide = {"claims": {"fields": claims_def.get("fields"),
                            "kinds": {k: {"causal": v.get("causal", False), "needs": checks_mod.needs(v)}
                                      for k, v in claims_def.get("kinds", {}).items()},
                            "rules": {k: v.get("description", "") for k, v in claims_def.get("rules", {}).items()},
                            "causal_lexicon": claims_def.get("causal_lexicon")},
                 "sections": text_slots}
        wmsgs = [{"role": "system", "content": _system(pkg, rep)},
                 {"role": "user", "content": "Все факты прогона: " + json.dumps({"facts": att.model_facts()},
                                                                               ensure_ascii=False)
                  + "\nСправочники утверждений и разделы: " + json.dumps(guide, ensure_ascii=False)
                  + "\nЗаполни таблицу утверждений (каждое — с fact_ids и типом; рекомендация — только правилом) "
                    "и текст разделов; числа — только ссылками {{fact_id}}."}]
        s = step("write")
        cur_step["s"] = s
        answer, found = None, []
        for k in range(2):
            body = dict(_base_body(rep, ctx.run_id), messages=wmsgs, tools=tools, tool_choice="none",
                        response_format={"type": "json_schema",
                                         "json_schema": {"name": "report_write", "strict": True, "schema": wschema}})
            if not tools:
                body.pop("tools")
                body.pop("tool_choice")
            resp = client.chat(body, "write")
            raw = resp["message"].get("content") or ""
            try:
                answer = json.loads(raw)
            except ValueError:
                answer = raw
            found = checks_mod.run(answer, att.by_id, claims_def, text_slots, required, rep["checks"],
                                   att.identities)
            trace["checks"] = found
            if not found:
                break
            if k == 0:
                wmsgs += [{"role": "assistant", "content": raw},
                          {"role": "user", "content": "Проверки не пройдены — исправь ответ:\n" + "\n".join(
                              f"- {c['check']} ({c['block']}): {c['message']}" for c in found)}]
        done(s)
        snap = ctx.source.snapshot(pkg.hash())
        snap["params"], snap["scope"] = ctx.params, ctx.scope
        for f in att.facts:
            f["snapshot_id"] = snap["snapshot_id"]
        data = {"version": snap.get("version"), "guarantee": snap.get("guarantee"), "taken_at": snap.get("taken_at"),
                "snapshot_id": snap["snapshot_id"], "package_hash": pkg.hash()}
        status = "generated" if not found else "failed"
        doc = document.build(rep, pkg, att.facts, att.tables, answer, data, status, found, ctx.params, ctx.scope,
                             rep.get("theme", "default"))
        return {"snapshot": snap, "document": doc, "facts": att.facts, "checks": found, "info": info}
    finally:
        if att.runner:
            att.runner.close()
            ctx.hooks.executor_stderr(att.runner.stderr_tail())
        ctx.source.close()


def _dump(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def perform(pkg, rep, cfg, params, scope, make_source, run_id, trace, out=None, hooks=None) -> dict:
    """Попытки прогона (повтор при `consistency_lost`, не больше 2) → {snapshot, document, facts, checks, info}.

    `make_source()` — новый переходник на попытку. Ошибки — исключения (`RunError`, `FATAL`, ошибки модели);
    код и текст для потребителя — `outcome_of`. Трейс пополняется по ходу и при ошибке.
    """
    for n in range(1, 4):
        ctx = Context(pkg, rep, cfg, params, scope, make_source(), run_id, trace, out, hooks)
        try:
            result = _attempt(ctx, Attempt(ctx, n))
            trace["attempts"].append({"n": n, "error": None})
            return result
        except adapter.ConsistencyLost as e:
            trace["attempts"].append({"n": n, "error": str(e)})
            if n == 3:
                raise RunError("consistency_lost", f"данные менялись во время прогона 3 раза: {e}", 3) from None


ERRORS = (RunError, LLMError, LLMTruncated, LoopGuard) + FATAL


def outcome_of(e: Exception) -> tuple[str, str]:
    return getattr(e, "code", "run_error"), str(e)


def new_trace(run_id, rep, pkg_hash, params, scope, replay=False) -> dict:
    return {"run_id": run_id, "semconv": SEMCONV, "report": {"id": rep["id"], "package_hash": pkg_hash},
            "params": params, "scope": scope, "replay": replay, "started_at": _now(),
            "attempts": [], "steps": [], "checks": [], "outcome": None}


def finish_trace(trace) -> None:
    trace["finished_at"] = _now()
    calls = [c for s in trace["steps"] for c in s.get("llm_calls", [])]
    trace["totals"] = {"llm_calls": len(calls),
                       "cost": sum((c.get("cost") or 0) for c in calls),
                       "input_tokens": sum((c.get("usage") or {}).get("prompt_tokens") or 0 for c in calls),
                       "output_tokens": sum((c.get("usage") or {}).get("completion_tokens") or 0 for c in calls)}
    for s in trace["steps"]:
        s.pop("_t0", None)


def execute(package, params=None, scope=None, source_file=None, out_dir=None, case=None, snapshot_file=None) -> dict:
    """→ {ok, code, errors, out, warnings, _exit}."""
    env = config.environ()
    try:
        cfg = config.Config(env)
    except config.ConfigError as e:
        return _fail("config_missing", str(e), None, 2)
    v = validate(package)
    if not v["ok"]:
        return {**v, "_exit": 1}
    pkg = load_package(package)
    rep = resolved(pkg)
    rep.setdefault("id", rep.get("id"))
    snap_in = None
    if snapshot_file:
        try:
            snap_in = adapter.read_snapshot(snapshot_file)
        except OSError as e:
            return _fail("usage", f"слепок не читается: {e}", None, 2)
        if snap_in.get("package_hash") != pkg.hash():
            return _fail("package_mismatch", "пакет изменился после снятия слепка: строгое воспроизведение невозможно",
                         None, 1)
        params = snap_in.get("params") or {}
        scope = snap_in.get("scope") or {}
    elif case:
        c = next((c for c in rep.get("cases", []) if c.get("name") == case), None)
        if c is None:
            return _fail("usage", f"контрольного случая {case} нет в report.yaml → cases", None, 2)
        params, scope = c.get("params") or {}, c.get("scope") or {}
    params, scope = params or {}, scope or {}
    for what, data, schema in (("params", params, rep.get("params") or {}), ("scope", scope, rep.get("scope") or {})):
        errs = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(data)]
        if errs:
            return _fail("usage", f"{what}: {'; '.join(errs)}", None, 2)
    out = Path(out_dir or ".").resolve()
    out.mkdir(parents=True, exist_ok=True)
    for name in ("document.json", "facts.json", "snapshot.json.gz", "trace.json", "report.html"):
        (out / name).unlink(missing_ok=True)

    src_conf = {}
    if snap_in is None:
        if not source_file:
            return _fail("usage", "нужен --source <файл конфига источника>", None, 2)
        try:
            src_conf = load(Path(source_file)) or {}
        except Exception as e:  # noqa: BLE001
            return _fail("usage", f"конфиг источника не читается: {e}", None, 2)
        dsn = env.get(src_conf.get("dsn_env") or "")
        if not dsn:
            return _fail("config_missing", f"переменная {src_conf.get('dsn_env')} с DSN источника не задана", None, 2)

    run_id = uuid.uuid4().hex
    trace = new_trace(run_id, rep, pkg.hash(), params, scope, bool(snap_in))

    def make_source():
        if snap_in is not None:
            return adapter.ReplaySource(snap_in)
        return postgres_source(pkg, rep, dsn, src_conf, scope)

    try:
        result = perform(pkg, rep, cfg, params, scope, make_source, run_id, trace, out)
        snap, doc = result["snapshot"], result["document"]
        if snap_in is None:
            adapter.write_snapshot(out / "snapshot.json.gz", snap)
        else:
            adapter.write_snapshot(out / "snapshot.json.gz", snap_in)
        _dump(out / "facts.json", result["facts"])
        _dump(out / "document.json", doc)
        from .render import build_html
        (out / "report.html").write_text(build_html(doc, pkg.dir), encoding="utf-8")
        if result["checks"]:
            raise RunError("checks_failed", f"проверки не пройдены: {len(result['checks'])}", 1)
        trace["outcome"] = {"status": "succeeded", "code": None}
        return {"ok": True, "code": None, "errors": [], "out": str(out), "warnings": [], "_exit": 0}
    except RunError as e:
        trace["outcome"] = {"status": "failed", "code": e.code, "message": str(e)}
        return _fail(e.code, str(e), out, e.exit_code)
    except FATAL as e:
        trace["outcome"] = {"status": "failed", "code": e.code, "message": str(e)}
        return _fail(e.code, str(e), out, 1 if isinstance(e, (adapter.SnapshotMiss, ToolTimeout)) else 3)
    except (LLMError, LLMTruncated) as e:
        trace["outcome"] = {"status": "failed", "code": e.code, "message": str(e)}
        return _fail(e.code, str(e), out, 3)
    except LoopGuard as e:
        trace["outcome"] = {"status": "failed", "code": e.code, "message": str(e)}
        return _fail(e.code, str(e), out, 1)
    except KeyboardInterrupt:
        trace["outcome"] = {"status": "interrupted", "code": "interrupted"}
        return _fail("interrupted", "прогон прерван", out, 130)
    finally:
        finish_trace(trace)
        _dump(out / "trace.json", trace)


def postgres_source(pkg, rep, dsn, src_conf, scope):
    """Переходник Postgres по конфигу источника (`--source` CLI или `sources.<имя>` инсталляции сервиса)."""
    version_sql = pkg.queries["version"].text if "version" in pkg.queries else None
    return adapter.PostgresSource(dsn, rep["source"].get("consistency", "none"), src_conf.get("schemas") or [], scope,
                                  src_conf, version_sql)


def _fail(code, message, out, exit_code) -> dict:
    return {"ok": False, "code": code, "errors": [{"file": "", "path": "", "code": code, "message": message,
                                                   "hint": ""}],
            "out": str(out) if out else None, "warnings": [], "_exit": exit_code}
