"""Пробник stand-speed (A4), круг 2: остатков круга 1 нет, ресурсы базового слепка на месте, кэш сборки цел,
его размер ограничен `builder.gc` (R5). Не `test_*` — pytest сам его не собирает."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _docker import PREFIX, docker, load_base, snapshot  # noqa: E402


def test_probe_leftovers_removed():
    now = snapshot()
    left = {k: [n for n in v if n.startswith(PREFIX)] for k, v in now.items()}
    assert not any(left.values()), f"остатки круга 1 не убраны до тестов: {left}"


def test_probe_base_kept():
    base, now = load_base(), snapshot()
    lost = {k: sorted(set(v) - set(now[k])) for k, v in base.items()}
    assert not any(lost.values()), f"чистка круга удалила ресурсы базового слепка: {lost}"


def test_probe_build_cache_kept():
    rows = dict(line.split("\t", 1) for line in docker("system", "df", "--format", "{{.Type}}\t{{.Size}}").splitlines())
    size = rows.get("Build Cache", "0B")
    assert size not in ("0B", "0"), f"кэш сборки пуст ({size}) — чистка круга его снесла"


def test_probe_builder_gc_limited():
    p = Path("/etc/docker/daemon.json")
    assert p.exists(), "нет /etc/docker/daemon.json — размер кэша сборки не ограничен"
    gc = json.loads(p.read_text()).get("builder", {}).get("gc", {})
    assert gc.get("enabled") is True and (gc.get("defaultKeepStorage") or gc.get("policy")), \
        f"builder.gc в daemon.json не ограничивает кэш: {gc}"
