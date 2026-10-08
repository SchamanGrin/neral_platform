"""Загрузка пакета: три обязательных файла, наследование `extends` (R42), умолчания модуля (R41), хэш артефакта.

Слияние `extends`: словари — рекурсивно, списки заменяются целиком, `null` удаляет ключ; глубина ≤ 5, цикл — ошибка.
Для каждого значения запоминается файл, где оно задано: ошибка проверки указывает на исходный файл.
"""

import copy
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from . import defaults, queries as qmod
from .yamlio import LoadError, load

REQUIRED = ("report.yaml", "dataset.yaml", "methodology.md")
MAX_EXTENDS = 5


@dataclass
class Issue:
    file: str
    path: str
    code: str
    message: str
    hint: str = ""
    severity: str = "error"

    def as_dict(self) -> dict:
        return {"file": self.file, "path": self.path, "code": self.code, "message": self.message, "hint": self.hint}


@dataclass
class Package:
    dir: Path
    report: dict = field(default_factory=dict)
    dataset: dict = field(default_factory=dict)
    methodology: str = ""
    queries: dict = field(default_factory=dict)
    origin: dict = field(default_factory=dict)       # ("report.yaml" | "dataset.yaml", путь-кортеж) → файл
    extended_files: list = field(default_factory=list)
    issues: list = field(default_factory=list)

    @property
    def tools_py(self) -> Path | None:
        p = self.dir / "tools.py"
        return p if p.is_file() else None

    def file_of(self, part: str, path: tuple) -> str:
        """Файл, где задано значение по пути (самый длинный известный префикс)."""
        p = tuple(path)
        while p:
            if (part, p) in self.origin:
                return self.origin[(part, p)]
            p = p[:-1]
        return self.origin.get((part, ()), str(self.dir / part))

    def hash(self) -> str:
        """sha256 артефакта: все файлы пакета и унаследованные файлы (по содержимому развёрнутого набора)."""
        h = hashlib.sha256()
        files = sorted(p for p in self.dir.rglob("*") if p.is_file() and not _ignored(p, self.dir))
        for p in files:
            h.update(str(p.relative_to(self.dir)).encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
        for p in sorted(set(self.extended_files)):
            h.update(b"extends\0" + str(p).encode() + b"\0" + hashlib.sha256(Path(p).read_bytes()).digest())
        return h.hexdigest()


def _ignored(p: Path, root: Path) -> bool:
    parts = p.relative_to(root).parts
    return any(x.startswith(".") or x == "__pycache__" for x in parts)


def merge(base, over):
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            if v is None:
                out.pop(k, None)
            elif k in out:
                out[k] = merge(out[k], v)
            else:
                out[k] = copy.deepcopy(v)
        return out
    return copy.deepcopy(over)


def _walk(data, path=()):
    yield path
    if isinstance(data, dict):
        for k, v in data.items():
            yield from _walk(v, path + (k,))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            yield from _walk(v, path + (i,))


def _load_chain(pkg: Package, part: str) -> dict:
    """Файл пакета с цепочкой `extends` → слитое содержимое; провенанс — в pkg.origin."""
    chain: list[tuple[Path, dict]] = []
    path = pkg.dir / part
    seen = []
    while True:
        resolved = path.resolve()
        if resolved in seen:
            pkg.issues.append(Issue(str(pkg.dir / part), "/extends", "extends_cycle",
                                    f"цикл extends: {' → '.join(str(s) for s in seen + [resolved])}",
                                    "уберите взаимное наследование"))
            return {}
        seen.append(resolved)
        try:
            data = load(path)
        except LoadError as e:
            pkg.issues.append(Issue(str(e.file), "", "parse_error", e.message, "исправьте синтаксис файла"))
            return {}
        except OSError:
            pkg.issues.append(Issue(str(chain[-1][0] if chain else pkg.dir / part), "/extends", "extends_missing",
                                    f"extends: нет файла {path}", "путь — относительно файла, который наследует"))
            return {}
        if data is None:
            data = {}
        if not isinstance(data, dict):
            pkg.issues.append(Issue(str(path), "", "parse_error", "ожидался словарь (ключ: значение)", ""))
            return {}
        chain.append((path, data))
        ext = data.get("extends")
        if not ext:
            break
        if len(chain) > MAX_EXTENDS:
            pkg.issues.append(Issue(str(path), "/extends", "extends_depth", f"глубина extends больше {MAX_EXTENDS}",
                                    "сократите цепочку наследования"))
            return {}
        if str(ext).startswith("module:"):
            pkg.issues.append(Issue(str(path), "/extends", "extends_missing",
                                    f"extends: предустановки {ext} для {part} в модуле нет",
                                    "наследуйте файл другого пакета или общий файл"))
            return {}
        path = (path.parent / str(ext))
    result: dict = {}
    for p, data in reversed(chain):
        d = {k: v for k, v in data.items() if k != "extends"}
        result = merge(result, d)
        for sub in _walk(d):
            pkg.origin[(part, sub)] = str(p)
        if p.resolve() != (pkg.dir / part).resolve():
            pkg.extended_files.append(str(p.resolve()))
    return result


def resolve_claims(claims: dict) -> dict:
    c = copy.deepcopy(claims or {})
    fields = c.setdefault("fields", {})
    fields.setdefault("direction", copy.deepcopy(defaults.DIRECTION))
    fields.setdefault("share", copy.deepcopy(defaults.SHARE))
    kinds = {}
    for name, k in (c.get("kinds") or {}).items():
        k = dict(k or {})
        preset = k.pop("$preset", None)
        kinds[name] = merge(copy.deepcopy(defaults.KIND_PRESETS.get(preset, {})), k) if preset else k
        if preset:
            kinds[name]["$preset"] = preset
    c["kinds"] = kinds
    c.setdefault("rules", {})
    c.setdefault("causal_lexicon", list(defaults.CAUSAL_LEXICON))
    return c


def resolve_layout(layout: dict | None) -> dict:
    layout = copy.deepcopy(layout) if layout else {"extends": "module:standard"}
    ext = layout.pop("extends", None)
    if ext:
        name = str(ext).removeprefix("module:")
        base = copy.deepcopy(defaults.LAYOUTS.get(name, {}))
        layout = merge(base, layout)
        layout["_extends"] = name
    layout.setdefault("page", {"size": "A4", "orientation": "portrait"})
    layout.setdefault("sections", [])
    return layout


def default_cases(report: dict) -> list:
    props = (report.get("params") or {}).get("properties") or {}
    ex = {k: v["examples"][0] for k, v in props.items() if isinstance(v, dict) and v.get("examples")}
    sprops = (report.get("scope") or {}).get("properties") or {}
    sc = {k: v["examples"][0] for k, v in sprops.items() if isinstance(v, dict) and v.get("examples")}
    return [{"name": "default", "params": ex, "scope": sc}] if ex or not props else []


def load_package(path) -> Package:
    pkg = Package(Path(path).resolve())
    if not pkg.dir.is_dir():
        pkg.issues.append(Issue(str(pkg.dir), "", "package_missing", "каталога пакета нет", ""))
        return pkg
    for name in REQUIRED:
        if not (pkg.dir / name).is_file():
            pkg.issues.append(Issue(str(pkg.dir / name), "", "file_missing", f"нет обязательного файла {name}",
                                    "пакет — report.yaml, dataset.yaml, methodology.md (report new создаёт заготовку)"))
    if any(i.code == "file_missing" for i in pkg.issues):
        return pkg
    pkg.report = _load_chain(pkg, "report.yaml")
    pkg.dataset = _load_chain(pkg, "dataset.yaml")
    pkg.methodology = (pkg.dir / "methodology.md").read_text(encoding="utf-8")
    qf = pkg.dir / "queries.sql"
    if qf.is_file():
        pkg.queries, errs = qmod.parse(qf.read_text(encoding="utf-8"))
        for line, msg in errs:
            pkg.issues.append(Issue(str(qf), f"line {line}", "query_syntax", msg, "формат: `-- name: <имя>` и текст"))
    return pkg


def resolved(pkg: Package) -> dict:
    """report.yaml с применёнными умолчаниями — то, что исполняет механизм."""
    r = copy.deepcopy(pkg.report)
    r.setdefault("steps", list(defaults.STEPS))
    r.setdefault("tools", [])
    r.setdefault("prepare", [])
    r.setdefault("scope", {"type": "object", "properties": {}})
    r["claims"] = resolve_claims(r.get("claims"))
    r["layout"] = resolve_layout(r.get("layout"))
    r["checks"] = merge(copy.deepcopy(defaults.CHECKS), r.get("checks") or {})
    if "cases" not in r:
        r["cases"] = default_cases(r)
    r.setdefault("theme", defaults.THEME)
    return r
