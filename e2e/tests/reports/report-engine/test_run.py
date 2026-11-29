"""Прогон отчёта: документ из фактов, проверки F7, предохранитель, запросы к модели, повторы, конфиг, отказы
(A4–A7, A11, A12, A18, A19; спека, раздел 4)."""

import json
import time
from pathlib import Path

import pytest

from lib import llm_stub as ls
from lib import reports_cli as rc
from report_engine_kit import load, trace_of
from report_engine_pkgs import SCOPE_T1, T1, by_ref, good_write, sales_package

pytestmark = pytest.mark.local

ARTIFACTS = ("document.json", "trace.json", "snapshot.json.gz", "facts.json")


def num(v) -> float:
    return float(str(v))


def checks_failed(r, check: str):
    assert r.code == 1, r.describe()
    assert r.json["code"] == "checks_failed", r.describe()
    names = {c["check"] for c in trace_of(r)["checks"]}
    assert check in names, f"нет провала проверки {check}; есть {names}"


# --- A4 ---------------------------------------------------------------------------------------------------------

def test_T4_run_builds_document_from_facts(runner):
    """A4: прогон с вызовом тула → четыре артефакта, код 0; числа документа — из фактов; данные — только своей области."""
    def scenario(req):
        if req.step == "agent" and len(runner.stub.by_step("agent")) == 1:
            return ls.tool_call("segment_detail", {"segment": "B", **T1})
        return default(req)
    default = runner.stub.scenario
    runner.stub.scenario = scenario
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    assert r.json["ok"] is True, r.describe()
    for name in ARTIFACTS:
        assert (r.outdir / name).is_file(), f"нет {name}"
    facts = {f["id"]: f for f in load(r.outdir / "facts.json")}
    by = {f.get("ref"): f for f in facts.values() if f.get("ref")}
    assert num(by["total.current"]["value"]) == 400 and num(by["total.previous"]["value"]) == 350, by
    assert num(by["total.delta"]["value"]) == 50, "чужая область данных попала в расчёт или расчёт неверен"
    assert any(f["key"] == "item_delta.b2" and num(f["value"]) == 10 for f in facts.values()), \
        "нет факта F1 от тула агента"
    doc = load(r.outdir / "document.json")
    assert doc["status"] == "generated" and doc["data"]["guarantee"] == "strict", doc.get("data")
    for b in doc["blocks"]:
        if b["type"] in ("number", "kpi", "table", "chart"):
            assert b.get("fact_ids"), f"числовой блок без связи с фактами: {b}"
        for fid in b.get("fact_ids", []):
            assert fid in facts, f"блок ссылается на несуществующий факт {fid}"
    text = json.dumps(doc, ensure_ascii=False)
    assert "9000" not in text and "7000" not in text, "в документе числа чужой области данных"
    assert "{{" not in json.dumps([b for b in doc["blocks"] if b["type"] == "text"], ensure_ascii=False), \
        "в тексте остались неподставленные ссылки"


# --- A5, A6 -----------------------------------------------------------------------------------------------------

def _write_sequence(*builders):
    """Сценарий: i-й запрос write отвечает i-м построителем (по фактам запроса), остальное — по умолчанию."""
    calls = {"n": 0}

    def scenario(req):
        if req.step != "write":
            return ls.text("Дополнительных срезов не нужно.")
        i = min(calls["n"], len(builders) - 1)
        calls["n"] += 1
        return ls.answer(builders[i](req.facts()))
    return scenario


def bare_number(facts):
    w = good_write(facts)
    w["sections"][0]["paragraphs"][0]["text"] = "Сумма выросла на 50 рублей."
    return w


def test_T5_bare_number_retried_then_ok(runner, llm):
    """A5: голое число → повтор write с текстом ошибки; второй ответ чистый → успех."""
    runner.stub = llm(_write_sequence(bare_number, good_write))
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    writes = runner.stub.by_step("write")
    assert len(writes) == 2, f"ожидался один повтор write, запросов write: {len(writes)}"
    assert "bare_number" in writes[1].text() or "50 рублей" in writes[1].text(), \
        "повтор write не получил текст ошибки проверки"


def test_T5b_bare_number_twice_fails(runner, llm):
    """A5: голое число и в повторе → `checks_failed`, код 1, документ не помечен как сгенерированный."""
    runner.stub = llm(_write_sequence(bare_number))
    r = runner.run(runner.package())
    checks_failed(r, "bare_number")
    assert len(runner.stub.by_step("write")) == 2


def unknown_fact(facts):
    w = good_write(facts)
    w["sections"][0]["paragraphs"][0]["text"] = "Сумма выросла на {{f_000000000000}}."
    return w


def false_predicate(facts):
    w = good_write(facts)
    w["claims"][0]["direction"] = "down"           # Δ > 0, а строка утверждает падение
    return w


def wrong_rule(facts):
    w = good_write(facts)
    w["claims"][1]["rule"] = "cut_driver"          # правило пакета ложно: вклад B растёт, а правило — про падение
    return w


def causal_without_driver(facts):
    w = good_write(facts)
    w["sections"][0]["paragraphs"][0]["text"] = (
        "Сумма выросла из-за сезона: {{%s}}." % by_ref(facts, "total.delta")["id"])  # абзац связан с change
    return w


@pytest.mark.parametrize("builder,check", [
    (unknown_fact, "unknown_fact"),
    (false_predicate, "claim_predicate"),
    (wrong_rule, "rule"),
    (causal_without_driver, "causal_lexicon"),
], ids=["unknown_fact", "claim_predicate", "rule", "causal_lexicon"])
def test_T6_checks_reject(runner, llm, builder, check):
    """A6: ссылка на несуществующий факт, ложный предикат, рекомендация не по правилу, причинность без основания."""
    runner.stub = llm(_write_sequence(builder))
    r = runner.run(runner.package())
    checks_failed(r, check)


# --- A7 ---------------------------------------------------------------------------------------------------------

def test_T7_loop_guard(runner, llm):
    """A7: модель бесконечно вызывает тулы → остановка на 50 вызовах, `loop_guard`."""
    runner.stub = llm(lambda req: ls.tool_call("segment_detail", {"segment": "A", **T1}))
    r = runner.run(runner.package())
    assert r.code == 1, r.describe()
    assert r.json["code"] == "loop_guard", r.describe()
    assert len(runner.stub.requests) == 50, f"вызовов модели: {len(runner.stub.requests)}"


# --- A11, A12 ---------------------------------------------------------------------------------------------------

def test_T11_model_requests_and_no_key_leak(runner):
    """A11: параметры и заголовки запросов к модели; ключ — только в Authorization, нигде в артефактах и выводе."""
    pkg = runner.package()
    r = runner.run(pkg)
    assert r.code == 0, r.describe()
    trace = trace_of(r)
    run_id = trace["run_id"]
    rep = sales_package().files["report.yaml"]
    assert runner.stub.requests, "к модели не было запросов"
    for q in runner.stub.requests:
        b, h = q.body, q.headers
        assert h.get("authorization") == f"Bearer {runner.key}", "ключ не в Authorization"
        assert h.get("x-report-id") == rep["gateway_key"], h
        assert h.get("x-run-id") == run_id, f"X-Run-Id ≠ run_id трейса: {h.get('x-run-id')} / {run_id}"
        assert q.step in ("agent", "write"), h
        assert b.get("model") == rep["model"]["id"]
        assert b.get("provider") == rep["model"]["provider"], b.get("provider")
        assert b.get("temperature") == 0 and b.get("seed") == 7
        assert b.get("session_id") == run_id, "session_id ≠ id прогона"
        assert b.get("tools"), "нет tools в запросе"
        assert "parallel_tool_calls" not in b, "запрет параллельных вызовов не задан пакетом — не посылается"
    w = runner.stub.by_step("write")[-1].body
    rf = w.get("response_format") or {}
    assert rf.get("type") == "json_schema" and rf.get("json_schema", {}).get("strict") is True, rf
    leaks = [p.name for p in r.outdir.iterdir() if runner.key in p.read_bytes().decode("utf-8", "replace")]
    assert not leaks, f"ключ модели в артефактах: {leaks}"
    assert runner.key not in r.out + r.err, "ключ модели в выводе CLI"



def test_T11b_parallel_tool_calls_opt_in(runner):
    """A11: `model.parallel_tool_calls` задан в пакете → передаётся модели как есть."""
    p = sales_package().copy()
    p.files["report.yaml"]["model"]["parallel_tool_calls"] = False
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    assert runner.stub.requests and all(q.body.get("parallel_tool_calls") is False for q in runner.stub.requests)


def test_T11c_several_tool_calls_in_one_reply_run_in_order(runner, llm):
    """A11: несколько вызовов тулов в одном ответе модели выполняются по очереди, в порядке ответа."""
    from report_engine_kit import default_scenario

    def scenario(req):
        if req.step == "agent" and len(stub.by_step("agent")) == 1:
            a, b = ls.tool_call("boom", {"reason": "e2e-first"}), ls.tool_call("boom", {"reason": "e2e-second"})
            a.tool_calls = a.tool_calls + b.tool_calls
            return a
        return default_scenario(req)
    stub = llm(scenario)
    runner.stub = stub
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    second = stub.by_step("agent")[1].text()
    assert "e2e-first" in second and "e2e-second" in second, "ответы на оба вызова не дошли до модели"
    assert second.index("e2e-first") < second.index("e2e-second"), "ответы тулов не в порядке вызовов"
    calls = [c for s in trace_of(r)["steps"] for c in s.get("tool_calls", []) if c.get("tool") == "boom"]
    assert len(calls) == 2, calls

ENV_IMPORT = '''
import json as _json, os as _os, pathlib as _pl
_p = _pl.Path("@DUMP@") / ("import_env_" + str(_os.getpid()) + ".json")
_p.write_text(_json.dumps(dict(_os.environ)), encoding="utf-8")
'''

ENV_TOOL = '''

@tool
def env_dump(q: Query, note: str) -> Facts:
    """Пишет окружение вызова тула в файл пакета — для проверки изоляции секретов.

    Args:
        note: любая строка.
    """
    import json, os, pathlib
    (pathlib.Path("@DUMP@") / "call_env.json").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
    return Facts().add("ok", 1)


@tool
def long_text(q: Query, note: str) -> Facts:
    """Строковый факт сверх предела.

    Args:
        note: любая строка.
    """
    return Facts().add("text", "x" * 500)
'''


def test_T12_package_code_has_no_secrets(runner, db):
    """A12: код пакета при импорте (validate и run) и при вызове тула не видит ни ключа модели, ни DSN источника;
    к модели из тулов уходят только факты; строковый факт сверх предела — tool_error."""
    dump = runner.tmp / "dumps"          # вне пакета: дампы не меняют хэш проверяемого артефакта
    dump.mkdir()
    p = sales_package().copy()
    p.files["tools.py"] = (ENV_IMPORT + p.files["tools.py"] + ENV_TOOL).replace("@DUMP@", str(dump))
    p.files["report.yaml"]["prepare"].append({"as": "env", "tool": "env_dump", "args": {"note": "x"}})
    pkg = runner.package(p)
    v = runner.cli("validate", str(pkg), "--json")
    assert v.code == 0, v.describe()

    def scenario(req):
        if req.step == "agent" and len(runner.stub.by_step("agent")) == 1:
            return ls.tool_call("segment_detail", {"segment": "B", **T1})
        return default(req)
    default = runner.stub.scenario
    runner.stub.scenario = scenario
    r = runner.run(pkg)
    assert r.code == 0, r.describe()
    dumps = list(dump.glob("import_env_*.json")) + [dump / "call_env.json"]
    assert len(dumps) >= 3, f"код пакета не исполнялся при validate / run: {[d.name for d in dumps]}"
    secrets_ = {"ключ модели": runner.key, "пароль источника": db.server.password}
    for d in dumps:
        text = d.read_text(encoding="utf-8")
        for name, val in secrets_.items():
            assert val not in text, f"{name} виден коду пакета ({d.name})"
        assert "LLM_API_KEY" not in json.loads(text), f"переменная ключа передана коду пакета ({d.name})"
    tool_msgs = [m for q in runner.stub.requests for m in q.body.get("messages", []) if m.get("role") == "tool"]
    assert tool_msgs, "модели не передан результат тула"
    for m in tool_msgs:
        body = json.loads(m["content"]) if isinstance(m["content"], str) else m["content"]
        assert set(body) == {"facts"}, f"модели ушло не только факты: {sorted(body)}"
    long = sales_package().copy()
    long.files["tools.py"] += ENV_TOOL.replace("@DUMP@", str(dump))
    long.files["report.yaml"]["prepare"].append({"as": "lt", "tool": "long_text", "args": {"note": "x"}})
    r = runner.run(runner.package(long, "long"))
    assert r.code == 1 and r.json["code"] == "tool_error", r.describe()


# --- A18 --------------------------------------------------------------------------------------------------------

def _first_n(n, reply_fn, then):
    calls = {"n": 0}

    def scenario(req):
        calls["n"] += 1
        return reply_fn() if calls["n"] <= n else then(req)
    return scenario


def test_T18_retry_after_429(runner, llm):
    """A18: 429 с Retry-After дважды, затем 200 → успех, три попытки в трейсе."""
    from report_engine_kit import default_scenario
    runner.stub = llm(_first_n(2, lambda: ls.http_error(429, "1"), default_scenario))
    t0 = time.monotonic()
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    assert time.monotonic() - t0 >= 2, "пауза Retry-After не соблюдена"
    calls = [c for s in trace_of(r)["steps"] for c in s.get("llm_calls", [])]
    assert sum(1 for c in calls if c.get("status") == 429) == 2, calls


def test_T18b_retry_exhausted(runner, llm):
    """A18: 429 трижды → `llm_error`, код 3, три запроса."""
    runner.stub = llm(lambda req: ls.http_error(429, "0"))
    r = runner.run(runner.package())
    assert r.code == 3 and r.json["code"] == "llm_error", r.describe()
    assert len(runner.stub.requests) == 3


@pytest.mark.parametrize("status", [400, 500])
def test_T18c_no_retry_on_other_errors(runner, llm, status):
    """Раздел 4: прочие 4xx/5xx — без повтора, `llm_error`."""
    runner.stub = llm(lambda req: ls.http_error(status))
    r = runner.run(runner.package())
    assert r.code == 3 and r.json["code"] == "llm_error", r.describe()
    assert len(runner.stub.requests) == 1


def test_T38_error_in_body(runner, llm):
    """A38: HTTP 200 с объектом error в теле → llm_error, код 3, без повтора."""
    runner.stub = llm(lambda req: ls.body_error())
    r = runner.run(runner.package())
    assert r.code == 3 and r.json["code"] == "llm_error", r.describe()
    assert len(runner.stub.requests) == 1


def test_T18d_truncated(runner, llm):
    """A18: `finish_reason: length` → `llm_truncated`, код 3."""
    from report_engine_kit import default_scenario
    runner.stub = llm(lambda req: ls.truncated() if req.step == "write" else default_scenario(req))
    r = runner.run(runner.package())
    assert r.code == 3 and r.json["code"] == "llm_truncated", r.describe()


def test_T18e_schema_violation_retried(runner, llm):
    """A18: ответ write не по схеме (strict проигнорирован) → провал формы, повтор write, затем успех."""
    runner.stub = llm(_write_sequence(lambda facts: {"claims": []}, good_write))
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    writes = runner.stub.by_step("write")
    assert len(writes) == 2 and "form" in writes[1].text(), "повтор write без текста ошибки формы"


# --- A19 --------------------------------------------------------------------------------------------------------

def test_T19_timeout_variable_required(runner):
    """A19: без LLM_TIMEOUT_S → код 2, `config_missing`, к модели ни одного запроса."""
    r = runner.run(runner.package(), env=runner.env(LLM_TIMEOUT_S=None))
    assert r.code == 2 and r.json["code"] == "config_missing", r.describe()
    assert runner.stub.requests == []


def test_T19b_dotenv_fills_missing(runner):
    """A19: переменная только в `.env` каталога запуска → подхватывается."""
    work = runner.tmp / "work"
    work.mkdir()
    (work / ".env").write_text("LLM_TIMEOUT_S=30\n", encoding="utf-8")
    r = runner.run(runner.package(), cwd=work, env=runner.env(LLM_TIMEOUT_S=None))
    assert r.code == 0, r.describe()


def test_T19c_environment_wins_over_dotenv(runner):
    """A19: переменная и в окружении, и в `.env` → действует окружение."""
    work = runner.tmp / "work"
    work.mkdir()
    (work / ".env").write_text("LLM_BASE_URL=http://127.0.0.1:9/v1\nLLM_API_KEY=wrong-key-from-dotenv\n",
                               encoding="utf-8")
    r = runner.run(runner.package(), cwd=work)
    assert r.code == 0, r.describe()
    assert all(q.headers.get("authorization") == f"Bearer {runner.key}" for q in runner.stub.requests)


# --- раздел 4: отказы -------------------------------------------------------------------------------------------

def test_T20_source_unavailable(runner):
    """Раздел 4: источник недоступен → `source_error`, код 3, к модели не ходили."""
    r = runner.run(runner.package(), env=runner.env(E2E_SOURCE_DSN="postgresql://postgres:x@127.0.0.1:9/none"))
    assert r.code == 3 and r.json["code"] == "source_error", r.describe()
    assert runner.stub.requests == []


def test_T21_tool_error_on_prepare(runner):
    """Раздел 4: тул упал на prepare → `tool_error`, код 1, трейс есть, документа нет."""
    p = sales_package().copy()
    p.files["report.yaml"]["prepare"].append({"as": "b", "tool": "boom", "args": {"reason": "e2e-boom"}})
    r = runner.run(runner.package(p))
    assert r.code == 1 and r.json["code"] == "tool_error", r.describe()
    assert (r.outdir / "trace.json").is_file() and not (r.outdir / "document.json").exists()


def test_T22_tool_error_on_agent_goes_to_model(runner, llm):
    """Раздел 4: тул упал на шаге agent → ошибка возвращается модели, прогон продолжается."""
    from report_engine_kit import default_scenario

    def scenario(req):
        if req.step == "agent" and len(stub.by_step("agent")) == 1:
            return ls.tool_call("boom", {"reason": "e2e-agent-boom"})
        return default_scenario(req)
    stub = llm(scenario)
    runner.stub = stub
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    agent = stub.by_step("agent")
    assert len(agent) >= 2 and "e2e-agent-boom" in agent[1].text(), "ошибка тула не дошла до модели"
    calls = [c for s in trace_of(r)["steps"] for c in s.get("tool_calls", [])]
    assert any(c.get("tool") == "boom" and c.get("error") for c in calls), "вызов с ошибкой не в трейсе"


def test_T23_interrupt_leaves_no_document(runner, llm, tmp_path):
    """Раздел 4: прерывание (SIGINT) во время шага agent → документа нет, трейс есть."""
    import threading
    gate = threading.Event()

    def scenario(req):
        gate.set()
        time.sleep(20)
        return ls.text("поздно")
    runner.stub = llm(scenario)
    out = runner.out_dir()
    args = ["run", str(runner.package()), "--params", json.dumps(T1), "--scope", json.dumps(SCOPE_T1),
            "--source", str(runner.source_file()), "--out", str(out), "--json"]
    p = rc.start(args, runner.env(), runner.tmp)
    assert gate.wait(60), "прогон не дошёл до модели"
    r = rc.interrupt(p)
    assert r.code != 0, r.describe()
    assert not (out / "document.json").exists(), "после прерывания остался документ"
    assert (out / "trace.json").is_file(), "после прерывания нет трейса"


def test_T24_json_output_contract(runner):
    """R6: `--json` — один JSON-объект в stdout с ok / code / errors / out."""
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    j = r.json
    assert set(("ok", "code", "errors", "out")) <= set(j), j
    assert Path(j["out"]).resolve() == r.outdir.resolve(), j
