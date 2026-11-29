"""Ресурсы Docker на ВМ для пробников чистки круга (A4): снимок и файл базы вне каталога прогона."""

import json
import subprocess
from pathlib import Path

BASE = Path.home() / "stand-speed-probe-base.json"   # вне run/: чистка круга его не трогает
PREFIX = "ss-probe-"


def docker(*args: str) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True)
    assert r.returncode == 0, f"docker {' '.join(args)}: {r.stderr[-500:]}"
    return r.stdout


def snapshot() -> dict[str, list[str]]:
    return {
        "containers": docker("ps", "-a", "--format", "{{.Names}}").split(),
        "volumes": docker("volume", "ls", "-q").split(),
        "networks": docker("network", "ls", "--format", "{{.Name}}").split(),
    }


def save_base(snap: dict) -> None:
    BASE.write_text(json.dumps(snap), encoding="utf-8")


def load_base() -> dict:
    assert BASE.exists(), f"нет {BASE}: круг с probe_leftover.py не шёл на этой ВМ"
    return json.loads(BASE.read_text(encoding="utf-8"))
