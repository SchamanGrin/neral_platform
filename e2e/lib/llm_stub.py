"""Управляемая заглушка OpenAI-совместимого API модели (`POST /chat/completions`, `/v1/chat/completions`).

Тест задаёт сценарий — функцию «запрос → ответ» — и после прогона читает записанные запросы: заголовки и тела.
Шаг прогона заглушка узнаёт по заголовку `X-Step` (`agent`, `write`). Поток (`stream: true`) поддержан: весь ответ —
одним чанком, затем `usage` и `[DONE]`.
"""

import json
import threading
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable


@dataclass
class Request:
    path: str
    headers: dict[str, str]
    body: dict

    @property
    def step(self) -> str:
        return self.headers.get("x-step", "")

    def facts(self) -> list[dict]:
        """Все факты, которые механизм показал модели: JSON-объекты с ключом `facts` в содержимом сообщений."""
        out: dict[str, dict] = {}
        for m in self.body.get("messages", []):
            for obj in _json_objects(_text(m.get("content"))):
                for f in obj.get("facts", []) if isinstance(obj.get("facts"), list) else []:
                    if isinstance(f, dict) and "id" in f:
                        out[f["id"]] = f
        return list(out.values())

    def text(self) -> str:
        return "\n".join(_text(m.get("content")) for m in self.body.get("messages", []))


@dataclass
class Reply:
    status: int = 200
    content: str | None = None
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = "stop"
    headers: dict[str, str] = field(default_factory=dict)
    error: dict | None = None


def text(content: str) -> Reply:
    return Reply(content=content)


def tool_call(name: str, args: dict) -> Reply:
    call = {"id": "call_" + uuid.uuid4().hex[:8], "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
    return Reply(tool_calls=[call], finish_reason="tool_calls")


def answer(obj: dict) -> Reply:
    return Reply(content=json.dumps(obj, ensure_ascii=False))


def http_error(status: int, retry_after: str | None = None) -> Reply:
    h = {"Retry-After": retry_after} if retry_after is not None else {}
    return Reply(status=status, headers=h, error={"message": f"заглушка: {status}", "code": status})


def body_error() -> Reply:
    """HTTP 200, но в теле — объект error (так отвечают некоторые провайдеры при сбое после приёма запроса)."""
    return Reply(status=200, error={"message": "заглушка: ошибка провайдера", "code": 502})


def truncated() -> Reply:
    return Reply(content='{"claims": [', finish_reason="length")


class LLMStub:
    """Заглушка в потоке теста; `base_url` — для `LLM_BASE_URL` (с `/v1`; механизм добавляет `/chat/completions`)."""

    def __init__(self, scenario: Callable[[Request], Reply], host: str = "127.0.0.1"):
        self.scenario = scenario
        self.host = host
        self.requests: list[Request] = []
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {"_raw": raw.decode(errors="replace")}
                req = Request(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                with stub._lock:
                    stub.requests.append(req)
                rep = stub.scenario(req)
                if rep.status != 200 or rep.error is not None:
                    self._send(rep.status, {"error": rep.error or {}}, rep.headers)
                elif body.get("stream"):
                    self._stream(body, rep)
                else:
                    self._send(200, _completion(body, rep), rep.headers)

            def _send(self, status, obj, headers):
                b = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def _stream(self, body, rep):
                c = _completion(body, rep)
                msg = c["choices"][0]["message"]
                delta = {"role": "assistant", "content": msg["content"]}
                if msg.get("tool_calls"):
                    delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(msg["tool_calls"])]
                chunks = [
                    {"id": c["id"], "object": "chat.completion.chunk", "model": c["model"],
                     "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                    {"id": c["id"], "object": "chat.completion.chunk", "model": c["model"],
                     "choices": [{"index": 0, "delta": {}, "finish_reason": rep.finish_reason}],
                     "usage": c["usage"]},
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for ch in chunks:
                    self._chunk(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n")
                self._chunk("data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")

            def _chunk(self, s):
                b = s.encode()
                self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                self.wfile.flush()

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer((host, 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self._server.server_address[1]}/v1"

    def start(self) -> "LLMStub":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def by_step(self, step: str) -> list[Request]:
        return [r for r in self.requests if r.step == step]


def _completion(body: dict, rep: Reply) -> dict:
    msg = {"role": "assistant", "content": rep.content}
    if rep.tool_calls:
        msg["tool_calls"] = rep.tool_calls
    return {"id": "gen-" + uuid.uuid4().hex[:12], "object": "chat.completion", "model": body.get("model", "stub"),
            "provider": "stub", "choices": [{"index": 0, "message": msg, "finish_reason": rep.finish_reason}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost": 0.0001}}


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def _json_objects(s: str):
    dec = json.JSONDecoder()
    i = s.find("{")
    while i != -1:
        try:
            obj, end = dec.raw_decode(s, i)
        except ValueError:
            i = s.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            yield obj
            for v in obj.values():  # вложенные объекты с фактами (например, F0 по шагам prepare)
                if isinstance(v, dict) and "facts" in v:
                    yield v
        i = s.find("{", end)
