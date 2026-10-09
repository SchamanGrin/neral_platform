"""Модульные тесты правок механизма для сервиса: предел времени тула и stderr исполнителя (R9), лимит ключа (R12)."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from neral_reports import llm
from neral_reports.executor import Runner, ToolTimeout

TOOLS = '''from neral_reports import tool, Query, Facts


@tool
def slow(q: Query, seconds: int) -> Facts:
    """Спит и шумит в stderr.

    Args:
        seconds: сколько спать.
    """
    import sys, time
    sys.stderr.write("x" * 1_000_000)
    time.sleep(seconds)
    f = Facts()
    f.add("ok", 1)
    return f
'''


class ExecutorTimeout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "tools.py").write_text(TOOLS, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_big_stderr_does_not_block(self):
        r = Runner(self.dir, timeout=30)
        try:
            m = r.call("slow", {"seconds": 0}, lambda q: [])
        finally:
            r.close()
        self.assertEqual(m["op"], "result")
        self.assertLessEqual(len(r.stderr_tail()), 64 * 1024)

    def test_timeout_kills_executor(self):
        r = Runner(self.dir, timeout=1)
        t0 = time.monotonic()
        with self.assertRaises(ToolTimeout):
            r.call("slow", {"seconds": 60}, lambda q: [])
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIsNotNone(r.proc.poll())
        r.close()


class KeyLimit(unittest.TestCase):
    def test_402_key_limit_is_budget_exhausted_without_retry(self):
        cfg = mock.Mock(base_url="http://127.0.0.1:9/v1", api_key="k", timeout=5)
        body = json.dumps({"error": {"code": 402, "message": "Key limit exceeded",
                                     "metadata": {"limit_source": "openrouter_key_limit"}}}).encode()
        resp = mock.Mock(status=402, getheaders=lambda: [], read=lambda: body)
        conn = mock.Mock(getresponse=lambda: resp)
        calls = []
        c = llm.Client(cfg, "r", "run", 5, calls.append)
        with mock.patch.object(c, "_conn", return_value=conn):
            with self.assertRaises(llm.BudgetExhausted) as e:
                c.chat({"model": "m", "messages": []}, "agent")
        self.assertEqual(e.exception.code, "model_budget_exhausted")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
