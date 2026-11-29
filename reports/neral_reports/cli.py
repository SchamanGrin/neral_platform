"""CLI `report`: new / validate / run / replay / render / lint; команды автора (init, login, draft, open, publish, …)
— `workspace.py`. `--json` — один объект в stdout, журнал — в stderr.

Коды выхода (R6): 0 — успех; 1 — пакет не прошёл проверку или прогон провалил проверки; 2 — ошибка использования
или конфигурации; 3 — сбой зависимости (источник, модель).
"""

import argparse
import json
import sys
from pathlib import Path


def _emit(args, result: dict, text: str) -> int:
    code = result.pop("_exit", 0 if result.get("ok") else 1)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(text)
        for e in result.get("errors", []):
            print(f"  {e['file']} {e['path']}: {e['message']}" + (f"\n    → {e['hint']}" if e.get("hint") else ""))
    return code


def cmd_new(args) -> int:
    from . import newpkg, workspace
    ws = workspace.find_workspace(required=False)
    if ws is not None and args.dir == ".":            # рабочее пространство автора: файлы в корень, данные — сервис
        return workspace.guarded(lambda a: workspace.new_in_workspace(a, ws))(args)
    try:
        root = newpkg.create(args.rid, Path(args.dir), Path(args.source) if args.source else None, args.table,
                             Path(args.from_pkg) if args.from_pkg else None)
    except Exception as e:  # noqa: BLE001 — сообщение автору вместо трассировки
        return _emit(args, {"ok": False, "code": "new_failed", "errors": [
            {"file": "", "path": "", "code": "new_failed", "message": str(e), "hint": ""}], "out": None, "_exit": 2},
            f"report new: {e}")
    return _emit(args, {"ok": True, "code": None, "errors": [], "out": str(root)}, f"создан пакет {root}")


def cmd_validate(args) -> int:
    from .validate import validate
    res = validate(args.package, show_sql=args.show_sql)
    text = "пакет корректен" if res["ok"] else f"ошибок: {len(res['errors'])}"
    if args.show_sql and not args.json:
        for q in res.get("sql", []):
            text += f"\n-- {q['name']}\n{q['text']}"
    return _emit(args, res, text)


def _json_arg(v):
    if v is None:
        return None
    p = Path(v)
    if not v.lstrip().startswith(("{", "[")) and p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(v)


def cmd_run(args) -> int:
    from .run import execute
    try:
        params, scope = _json_arg(args.params), _json_arg(args.scope)
    except ValueError as e:
        return _emit(args, {"ok": False, "code": "usage", "errors": [], "out": None, "_exit": 2}, f"не JSON: {e}")
    res = execute(args.package, params, scope, args.source, args.out, case=args.case)
    return _emit(args, res, "отчёт построен: " + str(res.get("out")) if res.get("ok") else
                 f"прогон не удался: {res.get('code')}")


def cmd_replay(args) -> int:
    from .run import execute
    res = execute(args.package, None, None, args.source, args.out, snapshot_file=args.snapshot)
    return _emit(args, res, "отчёт построен по слепку: " + str(res.get("out")) if res.get("ok") else
                 f"повтор не удался: {res.get('code')}")


def cmd_render(args) -> int:
    from .browser import BrowserUnavailable
    from .lint import png_pages
    from .render import render_dir
    try:
        r = render_dir(Path(args.run_dir), Path(args.out) if args.out else None,
                       Path(args.package) if args.package else None)
    except (OSError, KeyError, ValueError) as e:
        return _emit(args, {"ok": False, "code": "usage", "errors": [{"file": "", "path": "", "code": "usage",
                                                                      "message": str(e), "hint": ""}],
                            "out": None, "_exit": 2}, f"render: {e}")
    res = {"ok": True, "code": None, "errors": [], "out": r["out"], "warnings": r["warnings"], "pages": None,
           "blocks": None}
    if args.png:
        try:
            info = png_pages(Path(r["html"]), Path(r["out"]) / "pages")
        except BrowserUnavailable as e:
            return _emit(args, {"ok": False, "code": e.code, "errors": [{"file": "", "path": "", "code": e.code,
                                                                         "message": str(e), "hint": "REPORTS_CHROME"}],
                                "out": r["out"], "warnings": r["warnings"], "_exit": 2}, str(e))
        res["pages"], res["blocks"] = info["pages"], info["blocks"]
    return _emit(args, res, f"report.html: {r['html']}" + (f", листов {res['pages']}" if res["pages"] else ""))


def cmd_lint(args) -> int:
    from .browser import BrowserUnavailable
    from .lint import lint
    html = Path(args.run_dir) / "report.html"
    if not html.is_file():
        return _emit(args, {"ok": False, "code": "usage", "errors": [], "issues": [], "out": None, "_exit": 2},
                     f"нет {html}: сначала report run или report render")
    try:
        res = lint(html)
    except BrowserUnavailable as e:
        return _emit(args, {"ok": False, "code": e.code, "errors": [], "issues": [], "out": None, "_exit": 2}, str(e))
    res.update({"code": None if res["ok"] else "lint_failed", "errors": [], "out": str(html.parent)})
    text = "вёрстка чистая" if not res["issues"] else "\n".join(
        f"  {i['severity']} {i['rule']} блок {i['block']} лист {i['page']}: {i['detail']}" for i in res["issues"])
    return _emit(args, res, text)


def cmd_pending(args) -> int:
    msg = f"report {args.cmd}: появится в следующей вехе реализации"
    return _emit(args, {"ok": False, "code": "not_implemented", "errors": [], "out": None, "_exit": 2}, msg)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="report", description="AI-отчёты: пакет → расчёты → выводы → документ. Автор: "
                                "report init → login → new → draft → open → publish")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("new", help="создать пакет отчёта")
    s.add_argument("rid", help="id отчёта: строчная латиница, цифры, _")
    s.add_argument("--dir", default=".", help="где создать каталог пакета")
    s.add_argument("--from", dest="from_pkg", help="унаследовать готовый пакет (extends)")
    s.add_argument("--source", help="конфиг источника (dsn_env, …) для черновика по таблице; в рабочем пространстве "
                                    "автора — имя источника из report sources")
    s.add_argument("--table", help="схема.таблица для черновика dataset.yaml")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_new)

    s = sub.add_parser("validate", help="проверить пакет: все ошибки за один проход")
    s.add_argument("package")
    s.add_argument("--show-sql", action="store_true", help="показать построенные запросы")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_validate)

    s = sub.add_parser("run", help="построить отчёт: расчёты, выводы модели, проверки, документ")
    s.add_argument("package")
    s.add_argument("--params", help="входы отчёта: JSON или файл")
    s.add_argument("--scope", help="область данных: JSON или файл")
    s.add_argument("--case", help="контрольный случай из report.yaml → cases")
    s.add_argument("--source", help="конфиг источника: dsn_env, schemas, statement_timeout_ms, max_rows, max_bytes")
    s.add_argument("--out", default=".", help="каталог результатов прогона")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("replay", help="построить отчёт строго по слепку данных, без обращения к источнику")
    s.add_argument("package")
    s.add_argument("--snapshot", required=True, help="snapshot.json.gz прогона")
    s.add_argument("--source", help="не используется: источник при повторе не читается")
    s.add_argument("--out", default=".")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_replay)

    s = sub.add_parser("render", help="HTML-листы отчёта (report.html) и, по желанию, картинки листов")
    s.add_argument("run_dir", help="каталог прогона (document.json)")
    s.add_argument("--package", help="пакет (по умолчанию — путь из document.json)")
    s.add_argument("--out", help="куда положить report.html и pages/ (по умолчанию — каталог прогона)")
    s.add_argument("--png", action="store_true", help="картинки листов pages/page-<n>.png (нужен chrome-headless-shell)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_render)

    s = sub.add_parser("lint", help="проверить вёрстку листов: ошибки и предупреждения с id блока")
    s.add_argument("run_dir", help="каталог прогона с report.html")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_lint)

    from .workspace import add_commands
    add_commands(sub)
    return p


def main(argv=None) -> int:
    args, _ = parser().parse_known_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
