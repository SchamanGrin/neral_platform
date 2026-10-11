"""Клиент модели: разбор ответа OpenRouter-совместимого API на локальном HTTP-сервере."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

from neral_reports.llm import Client, LLMError


def _serve(payload: dict) -> HTTPServer:
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _client(srv, attempts):
    cfg = SimpleNamespace(base_url=f"http://127.0.0.1:{srv.server_port}/api/v1", api_key="k", timeout=5)
    return Client(cfg, "rep", "r_1", 5, attempts.append)


class FinishReason(unittest.TestCase):
    def test_error_is_llm_error(self):
        # провайдер отверг запрос (например, схему ответа): 200, finish_reason error, текста нет
        srv = _serve({"id": "gen-1", "provider": "DeepInfra", "model": "m", "choices": [
            {"finish_reason": "error", "native_finish_reason": None,
             "message": {"role": "assistant", "content": None}}]})
        self.addCleanup(srv.shutdown)
        attempts = []
        with self.assertRaises(LLMError) as e:
            _client(srv, attempts).chat({"model": "m", "messages": []}, "write")
        self.assertEqual(e.exception.code, "llm_error")
        self.assertIn("finish_reason: error", attempts[0]["error"])

    def test_stop_returns_message(self):
        srv = _serve({"id": "gen-2", "choices": [{"finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": "{}"}}]})
        self.addCleanup(srv.shutdown)
        r = _client(srv, []).chat({"model": "m", "messages": []}, "write")
        self.assertEqual(r["message"]["content"], "{}")


if __name__ == "__main__":
    unittest.main()
