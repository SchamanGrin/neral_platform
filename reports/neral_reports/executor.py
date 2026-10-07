"""Процесс-исполнитель кода пакета (R10): импорт `tools.py` и вызовы тулов — только здесь.

Окружение исполнителя чистое: ни ключа модели, ни DSN и паролей источника. Данные тул получает через брокер —
запросы пересылаются основному процессу (веха 2). Протокол — JSON-строки в stdin / stdout.
"""

import importlib.util
import json
import os
import subprocess
import sys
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


def main() -> None:
    sys.dont_write_bytecode = True
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        if req["op"] == "schemas":
            print(json.dumps(_schemas(Path(req["package"])), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
