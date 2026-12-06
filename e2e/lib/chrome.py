"""Минимальный клиент `chrome-headless-shell` через `--remote-debugging-pipe` (протокол CDP), без зависимостей.

Тесту нужно немногое: открыть страницу, дождаться признака готовности, выполнить JS, снять консоль и сетевые
запросы, напечатать PDF. Браузер — `REPORTS_CHROME` или последний шелл из кэша Playwright
(`~/.cache/ms-playwright/chromium_headless_shell-<сборка>`, сборка закреплена); скачивание — только по команде владельца.
"""

import base64
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path


def find_chrome() -> Path:
    """`REPORTS_CHROME`, иначе закреплённая сборка шелла из кэша Playwright (`E2E_CHROME_BUILD`, по умолчанию 1234):
    эталоны и проверки вёрстки сравнимы только на одной версии браузера."""
    v = os.environ.get("REPORTS_CHROME")
    if v:
        return Path(v)
    build = os.environ.get("E2E_CHROME_BUILD", "1234")
    exe = (Path.home() / ".cache" / "ms-playwright" / f"chromium_headless_shell-{build}" /
           "chrome-headless-shell-linux64" / "chrome-headless-shell")
    if not exe.is_file():
        raise RuntimeError(f"нет chrome-headless-shell сборки {build}: задайте REPORTS_CHROME или E2E_CHROME_BUILD "
                           "(скачивание — по команде владельца)")
    return exe


class Chrome:
    def __init__(self):
        self.exe = find_chrome()
        self._id = 0
        self._buf = b""
        self.events: list[dict] = []
        self.session: str | None = None

    def __enter__(self) -> "Chrome":
        to_r, to_w = os.pipe()       # тест → браузер (fd 3 у браузера)
        from_r, from_w = os.pipe()   # браузер → тест (fd 4 у браузера)
        self._profile = tempfile.TemporaryDirectory()

        # дескрипторы 3 и 4 раздаёт bash (dash не умеет номера > 9) уже в дочернем процессе: preexec_fn небезопасен рядом с потоками теста
        args = ["--remote-debugging-pipe", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                "--font-render-hinting=none", "--no-first-run", f"--user-data-dir={self._profile.name}", "about:blank"]
        import fcntl
        hi_r, hi_w = fcntl.fcntl(to_r, fcntl.F_DUPFD, 10), fcntl.fcntl(from_w, fcntl.F_DUPFD, 10)  # не 3 и не 4
        os.close(to_r)
        os.close(from_w)
        to_r, from_w = hi_r, hi_w
        script = f'exec 3<&{to_r} 4>&{from_w} {to_r}<&- {from_w}>&- "$0" "$@"'
        self.proc = subprocess.Popen(["/bin/bash", "-c", script, str(self.exe), *args], pass_fds=(to_r, from_w),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(to_r)
        os.close(from_w)
        self._w, self._r = to_w, from_r
        return self

    def __exit__(self, *exc):
        try:
            self.call("Browser.close", session=False)
        except Exception:
            pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for fd in (self._w, self._r):
            try:
                os.close(fd)
            except OSError:
                pass
        self._profile.cleanup()

    # --- протокол -------------------------------------------------------------------------------------------

    def _send(self, msg: dict) -> None:
        os.write(self._w, json.dumps(msg).encode() + b"\0")

    def _recv(self, timeout: float) -> dict:
        import select
        end = time.monotonic() + timeout
        while b"\0" not in self._buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self._r], [], [], left)[0]:
                raise TimeoutError("браузер не ответил")
            chunk = os.read(self._r, 1 << 20)
            if not chunk:
                raise RuntimeError("браузер закрыл канал")
            self._buf += chunk
        raw, self._buf = self._buf.split(b"\0", 1)
        return json.loads(raw)

    def call(self, method: str, params: dict | None = None, session: bool = True, timeout: float = 60) -> dict:
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        if session and self.session:
            msg["sessionId"] = self.session
        self._send(msg)
        while True:
            m = self._recv(timeout)
            if m.get("id") == self._id:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
            if "method" in m:
                self.events.append(m)

    # --- страница -------------------------------------------------------------------------------------------

    def open(self, url: str, width: int = 1200, height: int = 1600, wait_ready: float | None = 60) -> None:
        target = self.call("Target.createTarget", {"url": "about:blank"}, session=False)["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True},
                                 session=False)["sessionId"]
        for domain in ("Page", "Runtime", "Network", "Log"):
            self.call(f"{domain}.enable")
        self.call("Emulation.setDeviceMetricsOverride",
                  {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
        self.call("Page.navigate", {"url": url})
        if wait_ready is None:   # страница без контракта reportReady (страница BI Lab): готовность ждёт сам тест
            self.ready_state = ""
            return
        end = time.monotonic() + wait_ready
        while time.monotonic() < end:
            try:
                state = self.eval("document.documentElement.dataset.reportReady || ''")
            except RuntimeError:     # контекст страницы ещё не создан — навигация идёт
                state = ""
            if state in ("1", "error"):
                self.ready_state = state
                return
            time.sleep(0.2)
        raise TimeoutError("страница отчёта не поставила reportReady")

    def eval(self, expr: str):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS: {r['exceptionDetails'].get('text')} {expr[:80]}")
        return r["result"].get("value")

    def js(self, body: str):
        """Выполнить тело функции и вернуть значение (JSON)."""
        return self.eval(f"(() => {{ {body} }})()")

    def console_errors(self) -> list[str]:
        out = []
        for e in self.events:
            if e["method"] == "Runtime.exceptionThrown":
                out.append(e["params"]["exceptionDetails"].get("text", ""))
            elif e["method"] == "Runtime.consoleAPICalled" and e["params"].get("type") == "error":
                out.append(" ".join(str(a.get("value", "")) for a in e["params"].get("args", [])))
            elif e["method"] == "Log.entryAdded" and e["params"]["entry"].get("level") == "error":
                out.append(e["params"]["entry"].get("text", ""))
        return out

    def requests(self) -> list[str]:
        return [e["params"]["request"]["url"] for e in self.events if e["method"] == "Network.requestWillBeSent"]

    def pdf(self) -> bytes:
        r = self.call("Page.printToPDF", {"preferCSSPageSize": True, "printBackground": True}, timeout=120)
        return base64.b64decode(r["data"])


def pdf_page_count(data: bytes) -> int:
    import re
    return len(re.findall(rb"/Type\s*/Page[^s]", data))
