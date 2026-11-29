"""CLI платформы: python -m neral_core <команда> <сценарий> [аргументы].

  list                          сценарии в scenarios/
  build <id> [--seed N] [--reuse-raw]
                                сборка на staging → проверки → атомарная подмена raw + mart → реестр;
                                --reuse-raw — без генерации: витрины и проверки поверх рабочего raw
  verify <id>                   проверки платформы, виджетов и сценария по рабочим схемам
  run <id> <шаг> [аргументы]    один модуль генератора сценария (scenarios.<id>.generator.<шаг>)
  grant <id>|--all              права роли web (только чтение) на реестр и витрины; neral build делает сам
  drop <id>                     снять сценарий с показа: данные, файлы виджетов, запись реестра (код остаётся)
  remove <id> [--yes]           удалить сценарий целиком: drop + каталог scenarios/<id>/ (без --yes — что удалит)
  new <id> [название]           scenarios/<id>/ из scenarios/_template
  smoke <id>|--all [--base URL]  через работающий web: страница, тема, конфиг, образцы вызовов функций (время — в отчёт)
  checksum <id> [--save|--compare [файл]]
                                контрольные суммы raw и mart; эталон по умолчанию — scenarios/<id>/tests/baseline.json
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from . import admin, checksum, db, pipeline, scenario as sc, smoke


def run_step(s: sc.Scenario, step: str, args: list[str]) -> int:
    """Шаг — «модуль [аргументы]»: generator → scenarios.<id>.generator, marts → scenarios.<id>.generator.marts."""
    name, *fixed = step.split()
    args = fixed + args
    module = s.module if name == "generator" else f"{s.module}.{name}"
    print(f"=== {s.id}: {module} {' '.join(args)}".rstrip(), flush=True)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(sc.REPO), str(sc.REPO / "core"),
                                                                     os.environ.get("PYTHONPATH")]))}
    return subprocess.call([sys.executable, "-m", module, *args], cwd=sc.REPO, env=env)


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
    if cmd == "new" and rest:
        return admin.new(rest[0], " ".join(rest[1:]) or None)
    if cmd == "grant" and rest:
        conn = db.connect()
        for i in (sc.available() if rest[0] == "--all" else [rest[0]]):
            admin.grant(conn, sc.load(i))
        return 0
    if cmd == "smoke" and rest:
        base = rest[rest.index("--base") + 1] if "--base" in rest else smoke.BASE
        results = [r for i in (sc.available() if rest[0] == "--all" else [rest[0]]) for r in smoke.run(sc.load(i), base)]
        pipeline.report(results)
        for r in results:  # замеры функций — в отчёт: время и размер ответа
            if r.check_id.startswith("SMOKE_fn") and r.passed:
                pipeline.log(f"    {r.check_name}: {r.actual}")
        failed = [r for r in results if not r.passed]
        pipeline.log(f"smoke: {len(results) - len(failed)}/{len(results)} пройдено")
        return 1 if failed else 0
    if cmd == "drop" and rest:  # и для сценария, чей каталог уже удалён: id проверяет функция в базе
        return admin.drop(rest[0], pipeline.GEO_ROOT)
    if cmd == "remove" and rest:
        return admin.remove(rest[0], pipeline.GEO_ROOT, yes="--yes" in rest)
    if cmd == "checksum" and rest:
        s = sc.load(rest[0])
        path = Path(rest[2]) if len(rest) > 2 else s.dir / "tests" / "baseline.json"
        sums = checksum.compute(s)
        if "--save" in rest:
            path.write_text(json.dumps(sums, indent=2, ensure_ascii=False) + "\n")
            admin.give_to_owner(path)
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
            seed = int(rest[rest.index("--seed") + 1]) if "--seed" in rest else None
            return pipeline.build(s, seed, reuse_raw="--reuse-raw" in rest)
        if cmd == "verify":
            return pipeline.verify(s)
        if len(rest) < 2:
            print("run <id> <шаг> [аргументы]", file=sys.stderr)
            return 2
        return run_step(s, rest[1], rest[2:])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
