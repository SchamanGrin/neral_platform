"""Клиент `chrome-headless-shell` через `--remote-debugging-pipe` (CDP) на стандартной библиотеке (R39, В21).

Нужен только для картинок листов, `lint` и PDF; `report.html` строится без браузера. Путь — `REPORTS_CHROME`, иначе
последняя сборка шелла из кэша Playwright. Скачивание браузера — только по команде владельца.
"""

import base64
import fcntl
import json
import os
import select
import tempfile
import time
from pathlib import Path


class BrowserUnavailable(Exception):
    code = "render_unavailable"


def find_chrome() -> Path:
    v = os.environ.get("REPORTS_CHROME")
    if v:
        p = Path(v)
        if not p.is_file():
            raise BrowserUnavailable(f"REPORTS_CHROME={v}: файла нет")
        return p
    cache = Path.home() / ".cache" / "ms-playwright"
    found = sorted(cache.glob("chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"),
                   key=lambda p: int(p.parts[-3].rsplit("-", 1)[1]) if p.parts[-3].rsplit("-", 1)[1].isdigit() else 0)
    if not found:
        raise BrowserUnavailable("нет chrome-headless-shell: задайте REPORTS_CHROME (скачивание — по команде владельца)")
    return found[-1]


class Chrome:
    def __init__(self):
        self.exe = find_chrome()
        self._id = 0
        self._buf = b""
        self.events: list = []
        self.session = None

    def __enter__(self):
        to_r, to_w = os.pipe()
        from_r, from_w = os.pipe()
        hi_r, hi_w = fcntl.fcntl(to_r, fcntl.F_DUPFD, 10), fcntl.fcntl(from_w, fcntl.F_DUPFD, 10)
        os.close(to_r)
        os.close(from_w)
        self._profile = tempfile.TemporaryDirectory()
        dn = os.open(os.devnull, os.O_RDWR)
        devnull = fcntl.fcntl(dn, fcntl.F_DUPFD, 10)     # не 3 и не 4: иначе затрёт канал браузера
        os.close(dn)
        args = [str(self.exe), "--remote-debugging-pipe", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                "--font-render-hinting=none", "--no-first-run", "--disable-extensions",
                f"--user-data-dir={self._profile.name}", "about:blank"]
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "FONTCONFIG_PATH")}
        self.pid = os.posix_spawn(str(self.exe), args, env, file_actions=[
            (os.POSIX_SPAWN_DUP2, hi_r, 3), (os.POSIX_SPAWN_DUP2, hi_w, 4),
            (os.POSIX_SPAWN_DUP2, devnull, 1), (os.POSIX_SPAWN_DUP2, devnull, 2),
            (os.POSIX_SPAWN_CLOSE, hi_r), (os.POSIX_SPAWN_CLOSE, hi_w), (os.POSIX_SPAWN_CLOSE, devnull)])
        os.close(hi_r)
        os.close(hi_w)
        os.close(devnull)
        self._w, self._r = to_w, from_r
        return self

    def __exit__(self, *exc):
        try:
            self.call("Browser.close", session=False, timeout=5)
        except Exception:  # noqa: BLE001
            pass
        for _ in range(50):
            pid, _st = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                break
            time.sleep(0.1)
        else:
            try:
                os.kill(self.pid, 9)
                os.waitpid(self.pid, 0)
            except OSError:
                pass
        for fd in (self._w, self._r):
            try:
                os.close(fd)
            except OSError:
                pass
        self._profile.cleanup()

    def _recv(self, timeout):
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

    def call(self, method, params=None, session=True, timeout=60):
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        if session and self.session:
            msg["sessionId"] = self.session
        os.write(self._w, json.dumps(msg).encode() + b"\0")
        while True:
            m = self._recv(timeout)
            if m.get("id") == self._id:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
            if "method" in m:
                self.events.append(m)

    def open(self, path: Path, width=1000, height=1400, wait=120):
        t = self.call("Target.createTarget", {"url": "about:blank"}, session=False)["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": t, "flatten": True}, session=False)["sessionId"]
        for d in ("Page", "Runtime", "Network", "Log"):
            self.call(f"{d}.enable")
        self.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1,
                                                         "mobile": False})
        self.call("Page.navigate", {"url": Path(path).resolve().as_uri()})
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                st = self.eval("document.documentElement.dataset.reportReady || ''")
            except RuntimeError:
                st = ""
            if st in ("1", "error"):
                return st
            time.sleep(0.1)
        raise TimeoutError("страница отчёта не готова (reportReady)")

    def eval(self, expr):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS: {r['exceptionDetails'].get('text')}")
        return r["result"].get("value")

    def console_errors(self):
        out = []
        for e in self.events:
            if e["method"] == "Runtime.exceptionThrown":
                d = e["params"]["exceptionDetails"]
                out.append((d.get("exception") or {}).get("description") or d.get("text", ""))
            elif e["method"] == "Runtime.consoleAPICalled" and e["params"].get("type") == "error":
                out.append(" ".join(str(a.get("value", a.get("description", ""))) for a in e["params"].get("args", [])))
            elif e["method"] == "Log.entryAdded" and e["params"]["entry"].get("level") == "error":
                out.append(e["params"]["entry"].get("text", ""))
        return out

    def requests(self):
        return [e["params"]["request"]["url"] for e in self.events if e["method"] == "Network.requestWillBeSent"]

    def screenshot(self, rect, scale=1.0) -> bytes:
        r = self.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True,
                                                 "clip": {**rect, "scale": scale}}, timeout=120)
        return base64.b64decode(r["data"])

    def pdf(self) -> bytes:
        r = self.call("Page.printToPDF", {"preferCSSPageSize": True, "printBackground": True}, timeout=180)
        return base64.b64decode(r["data"])
