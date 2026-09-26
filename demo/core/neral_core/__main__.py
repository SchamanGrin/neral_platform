"""CLI платформы: python -m neral_core <команда> <сценарий> [аргументы].

  list                          сценарии в scenarios/
  build <id> [--seed N ...]     полный прогон: шаги pipeline из scenario.yaml (аргументы — первому шагу)
  verify <id>                   шаги verify из scenario.yaml
  run <id> <шаг> [аргументы]    один модуль генератора: run aurevia marts --check-only
  checksum <id> [--save|--compare [файл]]
                                контрольные суммы raw и mart; эталон по умолчанию — scenarios/<id>/tests/baseline.json
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import checksum, scenario as sc


def run_step(s: sc.Scenario, step: str, args: list[str]) -> int:
    """Шаг — «модуль [аргументы]»: generator → scenarios.<id>.generator, marts → scenarios.<id>.generator.marts."""
    name, *fixed = step.split()
    args = fixed + args
    module = s.module if name == "generator" else f"{s.module}.{name}"
    print(f"=== {s.id}: {module} {' '.join(args)}".rstrip(), flush=True)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(sc.REPO), str(sc.REPO / "core"),
                                                                     os.environ.get("PYTHONPATH")]))}
    return subprocess.call([sys.executable, "-m", module, *args], cwd=sc.REPO, env=env)


def run_steps(s: sc.Scenario, key: str, args: list[str]) -> int:
    steps = s.manifest.get(key) or []
    if not steps:
        print(f"В {s.dir / 'scenario.yaml'} нет шагов {key}", file=sys.stderr)
        return 2
    t0 = time.time()
    for i, step in enumerate(steps):
        rc = run_step(s, step, args if i == 0 else [])
        if rc:
            print(f"ОШИБКА: {s.id}: шаг {step} завершился с кодом {rc}", file=sys.stderr)
            return rc
    print(f"=== {s.id}: {key} завершён за {time.time() - t0:.0f} с", flush=True)
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "list":
        for i in sc.available():
            s = sc.load(i)
            print(f"{s.id}\t/{s.slug}/\t{s.version}\t{s.title}")
        return 0
    if cmd == "checksum" and rest:
        s = sc.load(rest[0])
        path = Path(rest[2]) if len(rest) > 2 else s.dir / "tests" / "baseline.json"
        sums = checksum.compute(s)
        if "--save" in rest:
            path.write_text(json.dumps(sums, indent=2, ensure_ascii=False) + "\n")
            print(f"Эталон сохранён: {path} ({len(sums)} таблиц)")
            return 0
        if "--compare" in rest:
            diffs = checksum.compare(sums, path)
            for d in diffs:
                print("  РАЗЛИЧИЕ", d)
            print(f"{s.id}: {'совпадает с эталоном' if not diffs else f'{len(diffs)} расхождений с эталоном'} ({path.name})")
            return 1 if diffs else 0
        print(json.dumps(sums, indent=2, ensure_ascii=False))
        return 0
    if cmd in ("build", "verify", "run") and rest:
        s = sc.load(rest[0])
        if cmd == "build":
            return run_steps(s, "pipeline", rest[1:])
        if cmd == "verify":
            return run_steps(s, "verify", rest[1:])
        if len(rest) < 2:
            print("run <id> <шаг> [аргументы]", file=sys.stderr)
            return 2
        return run_step(s, rest[1], rest[2:])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
