"""LLM-клиент на стандартной библиотеке (В3): OpenAI Chat Completions к шлюзу или, временно, к OpenRouter.

Повторы — только 408 / 429 / 502 / 503, не больше 2, с паузой по `Retry-After`; прочие ошибки, ошибка в теле
ответа и обрыв — без повтора; 402 с `openrouter_key_limit` — код `model_budget_exhausted`. Поток не используется: отчёту нужен целый ответ. Ключ — только в заголовке запроса.
"""

import http.client
import json
import time
import urllib.parse

RETRY = {408, 429, 502, 503}
MAX_RETRIES = 2


class LLMError(Exception):
    code = "llm_error"


class BudgetExhausted(LLMError):
    """402 с `limit_source: openrouter_key_limit` — исчерпан лимит трат ключа; повтор бессмыслен."""
    code = "model_budget_exhausted"


class LLMTruncated(Exception):
    code = "llm_truncated"


class LoopGuard(Exception):
    code = "loop_guard"


class Client:
    def __init__(self, cfg, report_key: str, run_id: str, max_calls: int, on_attempt):
        self.cfg = cfg
        self.report_key = report_key
        self.run_id = run_id
        self.max_calls = max_calls
        self.calls = 0
        self.on_attempt = on_attempt     # трейс: запись каждой попытки
        u = urllib.parse.urlsplit(cfg.base_url.rstrip("/"))
        self._scheme, self._host, self._port = u.scheme, u.hostname, u.port
        self._path = (u.path or "") + "/chat/completions"

    def _conn(self):
        cls = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        return cls(self._host, self._port, timeout=self.cfg.timeout)

    def chat(self, body: dict, step: str) -> dict:
        body = dict(body, stream=False)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.cfg.api_key}",
                   "X-Report-Id": self.report_key, "X-Run-Id": self.run_id, "X-Step": step}
        attempt = 0
        while True:
            if self.calls >= self.max_calls:
                raise LoopGuard(f"предохранитель: {self.max_calls} вызовов модели за прогон")
            self.calls += 1
            attempt += 1
            t0 = time.monotonic()
            status, resp_headers, data, err = None, {}, None, None
            try:
                c = self._conn()
                c.request("POST", self._path, body=raw, headers=headers)
                r = c.getresponse()
                status, resp_headers = r.status, {k.lower(): v for k, v in r.getheaders()}
                text = r.read().decode("utf-8", "replace")
                c.close()
                try:
                    data = json.loads(text) if text else {}
                except ValueError:
                    err = f"ответ не JSON: {text[:200]}"
            except (OSError, http.client.HTTPException) as e:
                err = f"{type(e).__name__}: {e}"
            ms = int((time.monotonic() - t0) * 1000)
            rec = {"step": step, "status": status, "ms": ms, "attempt": attempt,
                   "request_id": resp_headers.get("x-request-id") or (data or {}).get("id")}
            if isinstance(data, dict) and status == 200 and not data.get("error"):
                usage = data.get("usage") or {}
                rec.update({"model": data.get("model"), "provider": data.get("provider"), "usage": usage,
                            "cost": usage.get("cost"),
                            "gen_ai.request.model": body.get("model"), "gen_ai.operation.name": "chat",
                            "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
                            "gen_ai.usage.output_tokens": usage.get("completion_tokens")})
            else:
                rec["error"] = err or json.dumps((data or {}).get("error"), ensure_ascii=False)[:500]
            self.on_attempt(rec)
            if err is None and status == 200 and isinstance(data, dict) and not data.get("error"):
                choice = (data.get("choices") or [{}])[0]
                if choice.get("finish_reason") == "length":
                    raise LLMTruncated("ответ модели обрезан по длине (finish_reason: length)")
                if choice.get("finish_reason") == "error":
                    # OpenRouter: провайдер не смог ответить (например, отверг схему) — статус 200, текста нет
                    rec["error"] = f"finish_reason: error ({choice.get('native_finish_reason')})"
                    raise LLMError(f"провайдер модели вернул ошибку без ответа (finish_reason: error, "
                                   f"{data.get('provider')}); проверьте схему ответа и провайдера")
                return {"message": choice.get("message") or {}, "finish_reason": choice.get("finish_reason"),
                        "usage": data.get("usage") or {}, "id": data.get("id")}
            if status in RETRY and attempt <= MAX_RETRIES:
                time.sleep(_retry_after(resp_headers.get("retry-after"), attempt))
                continue
            if status == 402 and "openrouter_key_limit" in (rec.get("error") or ""):
                raise BudgetExhausted(f"модель: 402: лимит трат ключа исчерпан: {rec['error']}")
            if status == 200:
                raise LLMError(f"модель вернула ошибку в теле ответа: {rec['error']}")
            raise LLMError(f"модель: {status or 'нет ответа'}: {rec.get('error') or ''}".strip())


def _retry_after(v, attempt) -> float:
    try:
        return min(max(float(v), 0.0), 60.0)
    except (TypeError, ValueError):
        return min(2.0 ** attempt, 30.0)
