"""`report validate` (R3): все ошибки пакета за один проход — `{file, path, code, message, hint}`.

Порядок: файлы и наследование → версия формата → JSON Schema частей → ссылки между частями (запросы, параметры,
тулы, поля, утверждения, макет) → пределы strict-схемы ответа → код пакета (импорт и схемы — в исполнителе).
"""

import json
import re
from importlib import resources
from pathlib import Path

import jsonschema

from . import defaults, executor, sqlbuild, stdtools, toolschema, writeschema
from .package import Issue, Package, load_package, resolved

FORMAT_MAJOR = 1
_TPL = re.compile(r"\$\{params\.([A-Za-z_][A-Za-z0-9_]*)\}")
PROVIDER_RULES = {"require_parameters": True, "allow_fallbacks": False, "data_collection": "deny", "zdr": True}
BLOCK_TYPES = {"text", "heading", "number", "kpi", "table", "chart", "image", "page_break", "columns", "methodology"}


def _schema(name: str) -> dict:
    return json.loads(resources.files("neral_reports").joinpath("schemas", name).read_text(encoding="utf-8"))


def _ptr(path) -> str:
    return "/" + "/".join(str(p) for p in path) if path else ""


class Checker:
    def __init__(self, pkg: Package):
        self.pkg = pkg
        self.issues: list[Issue] = list(pkg.issues)
        self.sql: list[dict] = []

    def add(self, part, path, code, message, hint=""):
        file = self.pkg.file_of(part, tuple(path)) if part in ("report.yaml", "dataset.yaml") else \
            str(self.pkg.dir / part)
        self.issues.append(Issue(file, _ptr(path), code, message, hint))

    # --- схемы ---------------------------------------------------------------------------------------------

    def schemas(self) -> None:
        for part, data, schema in (("report.yaml", self.pkg.report, "report.schema.json"),
                                   ("dataset.yaml", self.pkg.dataset, "dataset.schema.json")):
            v = jsonschema.Draft202012Validator(_schema(schema))
            for e in sorted(v.iter_errors(data), key=lambda e: list(e.absolute_path)):
                self.add(part, list(e.absolute_path), "schema", e.message,
                         f"см. схему neral_reports/schemas/{schema}")

    def format_fields(self, fv: str) -> None:
        """Поля формата 1.1 (`source.name`, `public`) в пакете 1.0 — ошибка: пакет 1.0 читается как прежде."""
        if fv != "1.0":
            return
        rep = self.pkg.report
        found = [(["source", "name"], "source.name")] if "name" in (rep.get("source") or {}) else []
        found += [(["public"], "public")] if "public" in rep else []
        for path, name in found:
            self.add("report.yaml", path, "format_field", f"поле {name} — с формата 1.1, а пакет объявляет 1.0",
                     'объявите format_version: "1.1" или уберите поле')

    # --- ссылки --------------------------------------------------------------------------------------------

    def run(self, show_sql: bool) -> None:
        rep = self.pkg.report
        r = resolved(self.pkg)
        params = set(((rep.get("params") or {}).get("properties") or {}))
        scope = list(((r.get("scope") or {}).get("properties") or {}))
        custom = executor.tool_schemas(self.pkg.dir) if self.pkg.tools_py else {"tools": {}, "errors": []}
        for e in custom["errors"]:
            self.add("tools.py", [e["tool"]] if e.get("tool") else [], "tool_schema", e["message"],
                     "аннотации: str, int, float, bool, list[...], Literal[...], Optional[...]")
        known_tools = stdtools.NAMES | set(custom["tools"]) | {e["tool"] for e in custom["errors"] if e.get("tool")}

        for k, want in PROVIDER_RULES.items():
            got = ((rep.get("model") or {}).get("provider") or {}).get(k)
            if got != want:
                self.add("report.yaml", ["model", "provider", k], "provider_settings",
                         f"model.provider.{k} должен быть {json.dumps(want)}, сейчас {json.dumps(got)}",
                         "без require_parameters OpenRouter молча отбрасывает параметры; fallback ломает повторяемость")
        for i, t in enumerate(rep.get("tools") or []):
            if t not in known_tools:
                self.add("report.yaml", ["tools", i], "unknown_tool", f"тул {t} не найден",
                         f"стандартные: {', '.join(sorted(stdtools.NAMES))}; свои — @tool в tools.py")

        aliases = set()
        for i, step in enumerate(rep.get("prepare") or []):
            if not isinstance(step, dict):
                continue
            base = ["prepare", i]
            alias, tname, args = step.get("as"), step.get("tool"), step.get("args") or {}
            if alias in aliases:
                self.add("report.yaml", base + ["as"], "duplicate_alias", f"имя расчёта {alias} повторяется")
            aliases.add(alias)
            for m in _TPL.finditer(json.dumps(args, ensure_ascii=False)):
                if m.group(1) not in params:
                    self.add("report.yaml", base + ["args"], "unknown_param",
                             f"расчёт {alias}: параметр ${{params.{m.group(1)}}} не объявлен в params",
                             "добавьте его в params.properties или исправьте имя")
            if tname in stdtools.SCHEMAS:
                self._std_args(base, alias, tname, args, scope, show_sql)
            elif tname in custom["tools"]:
                sch = custom["tools"][tname]["parameters"]
                for a in args:
                    if a not in sch["properties"]:
                        self.add("report.yaml", base + ["args", a], "unknown_arg", f"тул {tname}: аргумента {a} нет")
                for a in sch["required"]:
                    if a not in args and not toolschema.is_nullable(sch["properties"][a]):
                        self.add("report.yaml", base + ["args"], "missing_arg", f"тул {tname}: нет аргумента {a}")
            elif tname not in known_tools:
                self.add("report.yaml", base + ["tool"], "unknown_tool", f"расчёт {alias}: тул {tname} не найден")

        for name, q in self.pkg.queries.items():
            if name != "version" and not any(p.startswith("scope_") for p in q.params):
                self.add("queries.sql", [f"line {q.line}"], "scope_missing",
                         f"запрос {name} не объявляет параметр области scope_*",
                         "каждый запрос ограничивает данные областью: WHERE <поле> = :scope_<имя>")
            for p in q.params:
                if p.startswith("scope_") and p not in scope:
                    self.add("queries.sql", [f"line {q.line}"], "scope_unknown",
                             f"запрос {name}: параметр {p} не объявлен в report.yaml → scope")

        self._claims(r["claims"])
        self._layout(r, aliases)
        self._cases(r)
        self._dataset()
        if not self.pkg.methodology.strip():
            self.add("methodology.md", [], "empty", "methodology.md пуст", "опишите читателя, методику и инструкцию модели")

    def _std_args(self, base, alias, tname, args, scope, show_sql):
        probe = json.loads(_TPL.sub("x", json.dumps(args, ensure_ascii=False)))
        v = jsonschema.Draft202012Validator(stdtools.SCHEMAS[tname])
        for e in v.iter_errors(probe):
            self.add("report.yaml", base + ["args"] + list(e.absolute_path), "tool_args",
                     f"расчёт {alias} ({tname}): {e.message}")
        if "query" in args and "metric" in args:
            self.add("report.yaml", base + ["args"], "tool_args", f"расчёт {alias}: query и metric вместе нельзя")
        if "query" in args:
            q = self.pkg.queries.get(args["query"])
            if q is None:
                self.add("report.yaml", base + ["args", "query"], "unknown_query",
                         f"расчёт {alias}: запроса {args['query']} нет в queries.sql")
            else:
                given = set((args.get("args") or {})) | set(scope)
                for p in q.params:
                    if p not in given:
                        self.add("report.yaml", base + ["args", "args"], "query_param_missing",
                                 f"расчёт {alias}: запросу {q.name} нужен параметр {p}")
        elif "metric" in args:
            try:
                b = sqlbuild.build(self.pkg.dataset, args["metric"], args.get("by") or [], args.get("filters"),
                                   args.get("period_col"), periods=tname != "trend", scope_params=scope)
                if not any(s["name"] == b["name"] for s in self.sql):
                    self.sql.append(b)
            except sqlbuild.BuildError as e:
                self.add("report.yaml", base + ["args"], "query_build", f"расчёт {alias}: {e}",
                         "поля и показатели — из dataset.yaml; область — dataset.yaml → scope")
        else:
            self.add("report.yaml", base + ["args"], "tool_args", f"расчёт {alias}: нужен query или metric")

    def _claims(self, c):
        fields = c.get("fields", {})
        for kname, k in c.get("kinds", {}).items():
            base = ["claims", "kinds", kname]
            raw = ((self.pkg.report.get("claims") or {}).get("kinds") or {}).get(kname) or {}
            if raw.get("$preset") and raw["$preset"] not in defaults.KIND_PRESETS:
                self.add("report.yaml", base + ["$preset"], "unknown_preset",
                         f"тип {kname}: готового типа {raw['$preset']} нет",
                         f"готовые: {', '.join(defaults.KIND_PRESETS)}")
            if not k.get("predicates"):
                self.add("report.yaml", base, "kind_empty", f"тип {kname}: нет предикатов")
            self._predicates(base, k.get("predicates") or [], fields, f"тип {kname}")
        for rname, rule in c.get("rules", {}).items():
            base = ["claims", "rules", rname]
            if not rule.get("predicates"):
                self.add("report.yaml", base, "rule_empty", f"правило {rname} без условия",
                         "рекомендация разрешена только при истинном условии на фактах")
            self._predicates(base, rule.get("predicates") or [], fields, f"правило {rname}")
        slots = [s["slot"] for s in self._sections() if any(b.get("type") in defaults.TEXT_BLOCKS
                                                           for b in s.get("blocks", []))]
        for path, msg in writeschema.limit_issues(c, slots):
            self.add("report.yaml", list(path), "strict_limit", msg, "сократите справочник или разбейте поле")

    def _predicates(self, base, preds, fields, who):
        for i, p in enumerate(preds):
            if not isinstance(p, dict) or len(p) != 1:
                self.add("report.yaml", base + ["predicates", i], "predicate", f"{who}: предикат — объект с одним ключом")
                continue
            (name, arg), = p.items()
            if name not in defaults.PREDICATES:
                self.add("report.yaml", base + ["predicates", i], "unknown_predicate",
                         f"{who}: неизвестный предикат {name}", f"доступны: {', '.join(sorted(defaults.PREDICATES))}")
                continue
            if isinstance(arg, dict) and arg.get("field") and arg["field"] not in fields:
                self.add("report.yaml", base + ["predicates", i], "unknown_field",
                         f"{who}: поле {arg['field']} не объявлено в claims.fields")

    def _sections(self):
        r = resolved(self.pkg)
        return r["layout"].get("sections", [])

    def _layout(self, r, aliases):
        raw_sections = ((self.pkg.report.get("layout") or {}).get("sections"))
        for si, s in enumerate(r["layout"].get("sections", [])):
            for bi, b in enumerate(s.get("blocks", [])):
                path = ["layout", "sections", si, "blocks", bi] if raw_sections is not None else ["layout"]
                t = b.get("type", "")
                if t.startswith("custom:"):
                    if not (self.pkg.dir / "blocks" / f"{t[7:]}.js").is_file():
                        self.add("report.yaml", path + ["type"], "unknown_block", f"своего блока blocks/{t[7:]}.js нет")
                elif t not in BLOCK_TYPES:
                    self.add("report.yaml", path + ["type"], "unknown_block", f"тип блока {t} не известен",
                             f"типы: {', '.join(sorted(BLOCK_TYPES))}, custom:<имя>")
                spec = (b.get("props") or {}).get("spec")
                if spec and not (self.pkg.dir / "charts" / f"{spec}.vl.json").is_file():
                    self.add("report.yaml", path + ["props", "spec"], "unknown_chart", f"графика charts/{spec}.vl.json нет")
                refs = ([b["ref"]] if b.get("ref") else []) + list(b.get("refs") or []) + \
                       ([b["table"]] if b.get("table") else [])
                for ref in refs:
                    alias = ref.split(".", 1)[0]
                    if alias not in aliases:
                        self.add("report.yaml", path + ["ref" if b.get("ref") == ref else "refs"], "unknown_ref",
                                 f"блок ссылается на {ref}: расчёта {alias} нет в prepare",
                                 "ссылка — <as>.<ключ факта> шага prepare")

    def _cases(self, r):
        schema = r.get("params") or {}
        for i, case in enumerate(r.get("cases") or []):
            v = jsonschema.Draft202012Validator(schema)
            for e in v.iter_errors(case.get("params") or {}):
                self.add("report.yaml", ["cases", i, "params"], "case_params", f"случай {case.get('name')}: {e.message}")

    def _dataset(self):
        ds = self.pkg.dataset
        names = [f["name"] for d in ds.get("datasets", []) for f in d.get("fields", []) if isinstance(f, dict)]
        for s, field in (ds.get("scope") or {}).items():
            if field not in names:
                self.add("dataset.yaml", ["scope", s], "unknown_field", f"область {s}: поля {field} в наборах нет")
        if ds.get("period") and ds["period"] not in names:
            self.add("dataset.yaml", ["period"], "unknown_field", f"поле периода {ds['period']} в наборах нет")
        seen = set()
        for i, m in enumerate(ds.get("metrics", [])):
            if isinstance(m, dict) and m.get("name") in seen:
                self.add("dataset.yaml", ["metrics", i, "name"], "duplicate", f"показатель {m['name']} повторяется")
            seen.add(m.get("name") if isinstance(m, dict) else None)


def validate(path, show_sql: bool = False) -> dict:
    pkg = load_package(path)
    if any(i.code in ("file_missing", "package_missing") for i in pkg.issues):
        return _result(pkg.issues, None, [])
    fv = str(pkg.report.get("format_version", ""))
    if fv and fv.split(".")[0].isdigit() and int(fv.split(".")[0]) != FORMAT_MAJOR:
        issue = Issue(pkg.file_of("report.yaml", ("format_version",)), "/format_version", "unsupported_format",
                      f"формат пакета {fv} не поддерживается: модуль читает {FORMAT_MAJOR}.x",
                      "обновите модуль или пакет")
        return _result([issue], "unsupported_format", [])
    ch = Checker(pkg)
    ch.schemas()
    ch.format_fields(fv)
    if not any(i.code in ("parse_error", "extends_cycle", "extends_missing", "extends_depth") for i in ch.issues):
        ch.run(show_sql)
    return _result(ch.issues, None, ch.sql if show_sql else None)


def _result(issues, code, sql):
    errors = [i.as_dict() for i in issues if i.severity == "error"]
    out = {"ok": not errors, "code": code or ("package_invalid" if errors else None), "errors": errors, "out": None}
    if sql is not None:
        out["sql"] = sql
    return out
