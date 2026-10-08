"""Процесс-исполнитель кода пакета (R10): импорт `tools.py` и вызовы тулов — только здесь.

Окружение исполнителя чистое: ни ключа модели, ни DSN и паролей источника. Данные тул получает через брокер —
запросы пересылаются основному процессу (веха 2). Протокол — JSON-строки в stdin / stdout.
"""

import importlib.util
import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

SAFE_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")


def _env() -> dict:
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["PYTHONDONTWRITEBYTECODE"] = "1"   # __pycache__ в пакете изменил бы хэш артефакта
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def tool_schemas(package_dir: Path, timeout: float = 60) -> dict:
    """{"tools": {имя: схема}, "errors": [{tool, message}]} — импорт и схемы в отдельном процессе."""
    req = json.dumps({"op": "schemas", "package": str(package_dir)})
    p = subprocess.run([sys.executable, "-B", "-P", "-m", "neral_reports.executor"], input=req + "\n", capture_output=True,
                       text=True, env=_env(), cwd=str(package_dir), timeout=timeout)
    for line in reversed(p.stdout.splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {"tools": {}, "errors": [{"tool": None, "message": f"исполнитель упал: {p.stderr.strip()[-2000:]}"}]}


def _load_module(package_dir: Path):
    spec = importlib.util.spec_from_file_location("nr_package_tools", package_dir / "tools.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nr_package_tools"] = mod
    spec.loader.exec_module(mod)
    return mod


def _schemas(package_dir: Path) -> dict:
    from neral_reports import toolschema
    out = {"tools": {}, "errors": []}
    if not (package_dir / "tools.py").is_file():
        return out
    try:
        mod = _load_module(package_dir)
    except Exception as e:  # noqa: BLE001 — любая ошибка кода пакета — ошибка проверки
        out["errors"].append({"tool": None, "message": f"tools.py не импортируется: {type(e).__name__}: {e}"})
        return out
    for name in dir(mod):
        fn = getattr(mod, name)
        if callable(fn) and getattr(fn, "__nr_tool__", False):
            try:
                out["tools"][fn.__name__] = toolschema.build(fn)
            except toolschema.ToolSchemaError as e:
                out["errors"].append({"tool": fn.__name__, "message": str(e)})
    return out


class ToolTimeout(Exception):
    code = "tool_timeout"


STDERR_KEEP = 64 * 1024


class Runner:
    """Постоянный исполнитель на прогон: `call(tool, args, on_query)` — запросы тула идут в `on_query` (брокер).

    `timeout` — предел времени одного вызова тула (без времени запросов брокера): превышение — процесс исполнителя
    завершается, `ToolTimeout`. stderr вычитывается отдельным потоком (последние 64 КиБ — `stderr_tail()`), чтобы
    вывод кода пакета не блокировал протокол.
    """

    def __init__(self, package_dir: Path, timeout: float | None = None):
        self.timeout = timeout
        self.proc = subprocess.Popen([sys.executable, "-B", "-P", "-m", "neral_reports.executor", "--serve"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=_env(), cwd=str(package_dir))
        self._buf = b""
        self._err = bytearray()
        self._err_thread = threading.Thread(target=self._drain, daemon=True)
        self._err_thread.start()
        self._send({"op": "load", "package": str(package_dir)})
        self.loaded = self._recv(self.timeout)

    def _drain(self):
        for chunk in iter(lambda: self.proc.stderr.read1(65536), b""):
            self._err += chunk
            if len(self._err) > STDERR_KEEP:
                del self._err[:-STDERR_KEEP]

    def stderr_tail(self) -> str:
        return bytes(self._err).decode("utf-8", "replace")

    def _send(self, msg):
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _recv(self, timeout: float | None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        fd = self.proc.stdout.fileno()
        while b"\n" not in self._buf:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                self.kill()
                raise ToolTimeout(f"вызов тула дольше {timeout:g} с — исполнитель остановлен")
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                self.proc.wait(5)
                self._err_thread.join(1)
                raise RuntimeError(f"исполнитель кода пакета завершился: {self.stderr_tail().strip()[-2000:]}")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return json.loads(line)

    def call(self, tool: str, args: dict, on_query) -> dict:
        self._send({"op": "call", "tool": tool, "args": args})
        while True:
            m = self._recv(self.timeout)
            if m["op"] == "query":
                try:
                    self._send({"op": "rows", "rows": on_query(m)})
                except Exception as e:  # noqa: BLE001 — ошибка источника: тулу — отказ, причина — у брокера
                    self._send({"op": "query_error", "message": str(e)})
            else:
                return m

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(5)
        except Exception:  # noqa: BLE001
            self.kill()
        self._err_thread.join(1)


def _serve() -> None:
    from neral_reports import canon
    from neral_reports.api import Query
    proto_in, proto_out = sys.stdin, sys.stdout
    sys.stdout = sys.stderr                # print() кода пакета не ломает протокол
    mod, tools = None, {}

    def send(msg):
        proto_out.write(json.dumps(msg, ensure_ascii=False, default=str) + "\n")
        proto_out.flush()

    def transport(op, payload):
        send({"op": "query", "kind": op, **payload})
        reply = json.loads(proto_in.readline())
        if reply["op"] == "query_error":
            raise RuntimeError(f"источник: {reply['message']}")
        return [{k: canon.plain(v) for k, v in r.items()} for r in reply["rows"]]

    for line in proto_in:
        if not line.strip():
            continue
        req = json.loads(line)
        if req["op"] == "load":
            out = _schemas(Path(req["package"]))
            mod = sys.modules.get("nr_package_tools")
            tools = {n: getattr(mod, n) for n in out["tools"]} if mod else {}
            send(out)
        elif req["op"] == "call":
            fn = tools.get(req["tool"])
            if fn is None:
                send({"op": "error", "message": f"тул {req['tool']} не найден в tools.py"})
                continue
            try:
                res = fn(Query(transport), **req["args"])
                if res is None or not hasattr(res, "items"):
                    raise TypeError("тул должен вернуть Facts")
                send({"op": "result", "facts": res.items, "tables": res.tables})
            except Exception as e:  # noqa: BLE001 — ошибка кода пакета возвращается вызывающему
                send({"op": "error", "message": f"{type(e).__name__}: {e}"})


def main() -> None:
    sys.dont_write_bytecode = True
    if "--serve" in sys.argv:
        return _serve()
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        if req["op"] == "schemas":
            print(json.dumps(_schemas(Path(req["package"])), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
