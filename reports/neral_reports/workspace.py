"""CLI автора (задача author-workspace): рабочее пространство, ключ автора, данные без DSN, черновик в сервисе,
страница черновика, публикация, версии, самоописание.

Сеть — стандартная библиотека (`urllib`): колесо автора зависит только от PyYAML и jsonschema (R4). Ключ автора
живёт в каталоге настроек платформы (`credentials.json`, R8) или в `REPORT_TOKEN`; в рабочее пространство, вывод,
`.report/` и ответы `--json` он не попадает.

Коды выхода (R13): 0 — готово (черновик готов и `lint` чист); 1 — ошибки пакета, проверок, `lint`, прогон не удался;
2 — ошибка вызова: сеть, `401`, `403`, `409`, `410`, `507`, ответы 5xx, неверный вызов.
"""

import base64
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

KIT = Path(__file__).resolve().parent / "kit"
SKILL = "create-ai-report"
WS_FILE = Path(".report") / "workspace.json"
SERVICE_API = (1, 1)                 # контракт сервиса, с которым работает этот CLI (major, minor ≥)
MAX_FILES_BYTES = 10 * 1024 * 1024
NOT_PACKAGE = {"AGENTS.md", "CLAUDE.md", "examples"}        # комплект знаний в корне — не файлы пакета
WAIT_S = 30 * 60


class Fail(Exception):
    """Ошибка команды: код, текст и код выхода; `extra` — поля ответа `--json`."""

    def __init__(self, code: str, message: str, exit_code: int = 2, **extra):
        super().__init__(message)
        self.code, self.message, self.exit_code, self.extra = code, message, exit_code, extra


# --- вывод ----------------------------------------------------------------------------------------------------

def emit(args, result, text: str, exit_code: int = 0) -> int:
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False))
    elif text:
        print(text)
    return exit_code


def emit_fail(args, f: Fail) -> int:
    from .codes import hint
    body = {"ok": False, "code": f.code, "message": f.message, "hint": hint(f.code), **f.extra}
    print(f"report: {f.message}" + (f"\n  → {body['hint']}" if body["hint"] else ""), file=sys.stderr)
    if getattr(args, "json", False):
        print(json.dumps(body, ensure_ascii=False))
    return f.exit_code


# --- каталог настроек и ключ (R4a, R8) -------------------------------------------------------------------------

def settings_dir() -> Path:
    """Каталог настроек платформы: единственное место, где CLI знает раскладку ОС."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "neral-reports"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "neral-reports"
    return Path.home() / ".config" / "neral-reports"


def credentials_file() -> Path:
    return settings_dir() / "credentials.json"


def _cred_key(api: str, installation: str) -> str:
    return f"{api.rstrip('/')}|{installation}"


def read_credentials() -> dict:
    try:
        return json.loads(credentials_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_credentials(data: dict) -> None:
    f = credentials_file()
    if not data:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, f)


def token_for(api: str, installation: str) -> str:
    env = os.environ.get("REPORT_TOKEN")
    if env:
        return env.strip()
    entry = read_credentials().get(_cred_key(api, installation)) or {}
    if not entry.get("key"):
        raise Fail("no_key", "нет ключа автора — выполните report login")
    return entry["key"]


# --- рабочее пространство -------------------------------------------------------------------------------------

class Workspace:
    def __init__(self, root: Path, conf: dict):
        self.root, self.conf = root, conf
        self.api = conf["api"].rstrip("/")
        self.installation = conf["installation"]

    @property
    def dot(self) -> Path:
        return self.root / ".report"

    def client(self, token: bool = True) -> "Client":
        return Client(self.api, token_for(self.api, self.installation) if token else None)

    def report_id(self) -> str:
        from .yamlio import LoadError, load
        f = self.root / "report.yaml"
        if not f.is_file():
            raise Fail("usage", "в рабочем пространстве нет report.yaml — report new <id> или report pull <id>")
        try:
            rid = (load(f) or {}).get("id")
        except LoadError as e:
            raise Fail("package_invalid", f"report.yaml не читается: {e}", 1) from None
        if not isinstance(rid, str) or not rid:
            raise Fail("package_invalid", "в report.yaml нет id отчёта", 1)
        return rid

    def last(self) -> dict:
        try:
            return json.loads((self.dot / "last.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}


def find_workspace(start: Path | None = None, required: bool = True) -> Workspace | None:
    p = (start or Path.cwd()).resolve()
    for d in [p, *p.parents]:
        f = d / WS_FILE
        if f.is_file():
            try:
                return Workspace(d, json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError):
                raise Fail("no_workspace", f"{f} повреждён — report init --upgrade") from None
    if required:
        raise Fail("no_workspace", "каталог — не рабочее пространство: report init <каталог> --api … --installation …")
    return None


# --- HTTP -----------------------------------------------------------------------------------------------------

class Client:
    def __init__(self, api: str, token: str | None):
        self.api, self.token = api.rstrip("/"), token

    def _req(self, method: str, path: str, body=None, accept="application/json"):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": accept, "User-Agent": f"neral-report/{__version__}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return urllib.request.Request(self.api + path, data=data, method=method, headers=headers)

    def call(self, method: str, path: str, body=None, raw: bool = False, timeout: float = 120):
        try:
            with urllib.request.urlopen(self._req(method, path, body), timeout=timeout) as r:
                payload = r.read()
        except urllib.error.HTTPError as e:
            raise http_fail(e) from None
        except (urllib.error.URLError, OSError) as e:
            raise Fail("network_error", f"сервис {self.api} не ответил: {getattr(e, 'reason', e)}") from None
        if raw:
            return payload
        return json.loads(payload.decode("utf-8")) if payload else None

    def get(self, path: str, **kw):
        return self.call("GET", path, **kw)

    def post(self, path: str, body: dict, **kw):
        return self.call("POST", path, body, **kw)

    def events(self, path: str, timeout: float):
        """Поток SSE: (event, data) до `done` / `error` или конца потока."""
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            req = self._req("GET", path, accept="text/event-stream")
            if last:
                req.add_header("Last-Event-ID", last)
            with urllib.request.urlopen(req, timeout=60) as r:
                ev, data = None, []
                for raw in r:
                    line = raw.decode("utf-8").rstrip("\r\n")
                    if line.startswith("id:"):
                        last = line[3:].strip()
                    elif line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif line == "" and ev:
                        yield ev, "\n".join(data)
                        if ev in ("done", "error"):
                            return
                        ev, data = None, []
            return


def http_fail(e: urllib.error.HTTPError) -> Fail:
    try:
        body = json.loads(e.read().decode("utf-8"))
    except (ValueError, OSError):
        body = {}
    code = body.get("code") or f"http_{e.code}"
    msg = body.get("detail") or e.reason or f"HTTP {e.code}"
    if e.code == 401:
        return Fail("unauthenticated", "ключ недействителен — report login", 2)
    extra = {k: v for k, v in body.items() if k in ("errors", "blocks")}
    return Fail(code, f"{msg} ({code})", 1 if e.code == 422 else 2, status=e.code, **extra)


# --- init, login (R1, R2, R8, R25) ----------------------------------------------------------------------------

def _copy_kit(root: Path) -> None:
    shutil.copy2(KIT / "AGENTS.md", root / "AGENTS.md")
    shutil.copy2(KIT / "CLAUDE.md", root / "CLAUDE.md")
    for d in (root / ".claude" / "skills" / SKILL, root / ".agents" / "skills" / SKILL):
        if d.exists():
            shutil.rmtree(d)
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(KIT / "skill" / SKILL, d)
    ex = root / "examples"
    if ex.exists():
        shutil.rmtree(ex)
    shutil.copytree(KIT / "examples", ex)


def cmd_init(args) -> int:
    root = Path(args.dir).resolve()
    conf_file = root / WS_FILE
    if conf_file.exists() and not args.upgrade:
        raise Fail("usage", f"{root} — уже рабочее пространство; обновить комплект — report init --upgrade")
    root.mkdir(parents=True, exist_ok=True)
    conf = {}
    if conf_file.exists():
        try:
            conf = json.loads(conf_file.read_text(encoding="utf-8"))
        except ValueError:
            conf = {}
    api = (args.api or conf.get("api") or "").rstrip("/")
    inst = args.installation or conf.get("installation")
    if not api or not inst:
        raise Fail("usage", "нужны --api <адрес сервиса> и --installation <id>")
    _copy_kit(root)
    gi = root / ".gitignore"
    lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    if ".report/" not in lines:
        gi.write_text("\n".join([*lines, ".report/"]) + "\n", encoding="utf-8")
    (root / ".report").mkdir(exist_ok=True)
    conf.update(api=api, installation=inst, kit_version=__version__)
    conf_file.write_text(json.dumps(conf, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    res = {"ok": True, "dir": str(root), "api": api, "installation": inst, "kit_version": __version__,
           "upgraded": bool(args.upgrade)}
    return emit(args, res, f"{'обновлён комплект' if args.upgrade else 'создано рабочее пространство'} {root}")


def cmd_login(args) -> int:
    ws = find_workspace(required=False)
    api = (args.api or (ws.api if ws else "")).rstrip("/")
    inst = args.installation or (ws.installation if ws else None)
    if not api or not inst:
        raise Fail("usage", "нужны --api и --installation (или запуск в рабочем пространстве)")
    key = sys.stdin.readline().strip()
    if not key:
        raise Fail("usage", "ключ автора читается из stdin: echo \"$KEY\" | report login …")
    who = Client(api, key).get("/v1/author/whoami")
    if who.get("installation") != inst:
        raise Fail("forbidden", f"ключ выдан для инсталляции {who.get('installation')}, а не {inst}")
    data = read_credentials()
    data[_cred_key(api, inst)] = {"api": api, "installation": inst, "author": who.get("author"),
                                  "key_id": who.get("key_id"), "key": key}
    write_credentials(data)
    res = {"ok": True, "author": who.get("author"), "key_id": who.get("key_id"), "expires": who.get("expires"),
           "file": str(credentials_file())}
    return emit(args, res, f"ключ {who.get('key_id')} автора {who.get('author')} сохранён в {credentials_file()}")


def cmd_logout(args) -> int:
    ws = find_workspace(required=False)
    api = (args.api or (ws.api if ws else "")).rstrip("/")
    inst = args.installation or (ws.installation if ws else None)
    data = read_credentials()
    if api and inst:
        data.pop(_cred_key(api, inst), None)
    else:
        data = {}
    write_credentials(data)
    return emit(args, {"ok": True}, "ключ удалён")


def cmd_whoami(args) -> int:
    who = find_workspace().client().get("/v1/author/whoami")
    return emit(args, who, f"{who['author']} ({who['key_id']}), права {', '.join(who['rights'])}, "
                           f"отчёты {', '.join(who['reports'])}, источники {', '.join(who['sources'])}, "
                           f"до {who['expires']}")


# --- данные (R3, R29, R35) ------------------------------------------------------------------------------------

def cmd_sources(args) -> int:
    rows = find_workspace().client().get("/v1/author/sources")
    return emit(args, rows, "\n".join(f"{s['name']}  схемы: {', '.join(s['schemas'])}" for s in rows) or
                "источников нет")


def cmd_tables(args) -> int:
    rows = find_workspace().client().get(f"/v1/author/sources/{_q(args.source)}/tables")
    return emit(args, rows, "\n".join(f"{t['schema']}.{t['name']}  {t['kind']}" for t in rows) or "таблиц нет")


def cmd_profile(args) -> int:
    path = f"/v1/author/sources/{_q(args.source)}/tables/{_q(args.table)}/profile"
    if args.column:
        path += "?column=" + urllib.parse.quote(args.column)
    res = find_workspace().client().get(path)
    lines = [f"{res['table']}: строк {res['rows']}" + (" (сводки скрыты: мало строк в области)"
                                                       if res.get("suppressed") else "")]
    for c in res["columns"]:
        extra = ", ".join(f"{k} {c[k]}" for k in ("distinct", "min", "max", "first", "last", "gaps_days") if k in c)
        lines.append(f"  {c['name']} {c['type']}: пустых {c['null_share']}" + (f", {extra}" if extra else ""))
    return emit(args, res, "\n".join(lines))


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def new_in_workspace(args, ws: Workspace) -> int:
    from . import newpkg
    columns, source = None, None
    if args.table:
        if not newpkg.TABLE_RE.match(args.table):
            raise Fail("usage", "таблица — в виде схема.таблица")
        c = ws.client()
        source = args.source
        if not source:
            names = [s["name"] for s in c.get("/v1/author/sources")]
            if len(names) != 1:
                raise Fail("usage", f"источников несколько ({', '.join(names)}) — укажите его: --source <имя>")
            source = names[0]
        res = c.get(f"/v1/author/sources/{_q(source)}/tables/{_q(args.table)}")
        columns = [(x["name"], x["type"]) for x in res["columns"]]
    try:
        root = newpkg.create(args.rid, ws.root, table=args.table, columns=columns, source_name=source, here=True)
    except ValueError as e:
        raise Fail("new_failed", str(e)) from None
    return emit(args, {"ok": True, "out": str(root), "report": args.rid, "source": source},
                f"заготовка отчёта {args.rid} в {root}")


# --- черновик (R10–R13) ---------------------------------------------------------------------------------------

def package_files(root: Path) -> dict[str, str]:
    out, total = {}, 0
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if not p.is_file() or any(x.startswith(".") or x == "__pycache__" for x in rel.parts):
            continue
        if rel.parts[0] in NOT_PACKAGE or p.suffix in (".pyc", ".pyo"):
            continue
        data = p.read_bytes()
        total += len(data)
        if total > MAX_FILES_BYTES:
            raise Fail("payload_too_large", "файлы пакета больше 10 МБ — уберите лишнее из рабочего пространства")
        out[rel.as_posix()] = base64.b64encode(data).decode("ascii")
    return out


def wait_draft(c: Client, draft_id: str) -> dict:
    """Итог черновика: SSE событий прогона, при обрыве — опрос (R13)."""
    end = time.monotonic() + WAIT_S
    try:
        for _ in c.events(f"/v1/author/drafts/{draft_id}/events", WAIT_S):
            pass
    except (urllib.error.URLError, OSError, ValueError):
        pass
    while True:
        d = c.get(f"/v1/author/drafts/{draft_id}")
        if d["status"] in ("ready", "failed") or time.monotonic() > end:
            return d
        time.sleep(1)


def save_draft(ws: Workspace, c: Client, d: dict) -> Path:
    """`.report/drafts/<n>/` — последний черновик версии n: итог, документ, факты, трейс, PNG листов."""
    target = ws.dot / "drafts" / str(d["version"])
    tmp = ws.dot / "drafts" / f".{d['version']}.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "pages").mkdir(parents=True)
    (tmp / "result.json").write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for name in ("document", "facts", "trace"):
        try:
            art = c.get(f"/v1/author/drafts/{d['draft_id']}/artifacts/{name}")
        except Fail as e:
            if e.extra.get("status") == 404:
                continue
            raise
        (tmp / f"{name}.json").write_text(json.dumps(art, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for i, _ in enumerate(d.get("pages") or [], 1):
        png = c.get(f"/v1/author/drafts/{d['draft_id']}/pages/{i}.png", raw=True)
        (tmp / "pages" / f"page-{i}.png").write_bytes(png)
    if target.exists():
        shutil.rmtree(target)
    tmp.rename(target)
    return target


def draft_exit(d: dict) -> int:
    lint = d.get("lint") or {}
    ok = d["status"] == "ready" and isinstance(lint, dict) and not lint.get("error") and not lint.get("issues") \
        and d.get("lint") is not None
    return 0 if ok else 1


def draft_text(d: dict, where: Path | None) -> str:
    lines = [f"черновик {d['draft_id']}: {d['status']}, версия {d['version']}"]
    e = d.get("error")
    if e:
        lines.append(f"  ошибка {e['code']}: {e['message']}" + (f"\n    → {e['hint']}" if e.get("hint") else ""))
    checks = d.get("checks") or {}
    for f in checks.get("failed") or []:
        lines.append(f"  проверка {f.get('check')} {f.get('block')}: {f.get('message')}")
    lint = d.get("lint") or {}
    if lint.get("error"):
        lines.append(f"  lint не выполнен: {lint['error'].get('message')}")
    for i in lint.get("issues") or []:
        lines.append(f"  lint {i.get('rule')} блок {i.get('block')} лист {i.get('page')}: {i.get('detail')}")
    if where:
        lines.append(f"  итог: {where}")
    lines.append(f"  страница: report open (или report open --draft {d['draft_id']})")
    return "\n".join(lines)


def _finish(args, ws: Workspace, c: Client, d: dict) -> int:
    where = save_draft(ws, c, d) if d["status"] in ("ready", "failed") else None
    out = dict(d, dir=str(where) if where else None)
    return emit(args, out, draft_text(d, where), draft_exit(d) if where else 1)


def cmd_draft(args) -> int:
    ws = find_workspace()
    rid = ws.report_id()
    body = {"report": rid, "files": package_files(ws.root)}
    if args.params:
        try:
            body["params"] = json.loads(Path(args.params).read_text(encoding="utf-8")
                                        if Path(args.params).is_file() else args.params)
        except ValueError as e:
            raise Fail("usage", f"--params — не JSON: {e}") from None
    if args.case:
        body["case"] = args.case
    c = ws.client()
    try:
        ref = c.post("/v1/author/drafts", body, timeout=300)
    except Fail as e:
        if e.code == "package_invalid":
            res = {"ok": False, "status": "invalid", "code": e.code, "version": None, "draft_id": None,
                   "errors": e.extra.get("errors") or [], "lint": None, "pages": []}
            text = "пакет не прошёл проверку:\n" + "\n".join(
                f"  {x['file']} {x['path']}: {x['message']}\n    → {x['hint']}" for x in res["errors"])
            print(text, file=sys.stderr)
            return emit(args, res, "", 1)
        raise
    ws.dot.mkdir(exist_ok=True)
    (ws.dot / "last.json").write_text(json.dumps({"report": rid, **ref}, ensure_ascii=False) + "\n",
                                      encoding="utf-8")
    d = wait_draft(c, ref["draft_id"])
    return _finish(args, ws, c, d)


def cmd_status(args) -> int:
    ws = find_workspace()
    draft_id = args.draft or ws.last().get("draft_id")
    if not draft_id:
        raise Fail("usage", "черновиков ещё не было — report draft")
    c = ws.client()
    d = wait_draft(c, draft_id) if not args.no_wait else c.get(f"/v1/author/drafts/{draft_id}")
    return _finish(args, ws, c, d)


# --- страница, публикация, версии (R14, R15, R17–R20) ---------------------------------------------------------

def cmd_open(args) -> int:
    import webbrowser
    ws = find_workspace()
    rid = ws.report_id()
    code = ws.client().post("/v1/codes", {"kind": "author", "report": rid})["code"]
    path = f"/author/{_q(ws.installation)}/{_q(rid)}"
    if args.draft:
        path += f"/d/{_q(args.draft)}"
    elif args.version is not None:
        path += f"/v/{int(args.version)}"
    url = f"{ws.api}{path}?code={urllib.parse.quote(code)}"
    opened = False
    try:
        opened = webbrowser.open(url)
    except webbrowser.Error:
        opened = False
    res = {"ok": True, "opened": opened, "url": url}
    return emit(args, res, ("открыта страница черновика" if opened else
                            f"браузера нет — откройте адрес в течение 2 минут:\n{url}"))


def cmd_publish(args) -> int:
    ws = find_workspace()
    rid = ws.report_id()
    version = args.version if args.version is not None else ws.last().get("version")
    if version is None:
        raise Fail("usage", "нет черновика — report draft, затем report publish")
    res = ws.client().post(f"/v1/author/reports/{_q(rid)}:publish", {"version": int(version)})
    e = res["embed"]
    md = [f"# Встраивание отчёта {rid}", "", f"Боевая версия: {res['version']}.", "",
          "## Web component", "", "```html", e["web_component"], "```", "", "## iframe", "", "```html", e["iframe"],
          "```", ""]
    if e.get("link"):
        md += ["## Ссылка", "", e["link"], ""]
    ws.dot.mkdir(exist_ok=True)
    (ws.dot / "embed.md").write_text("\n".join(md), encoding="utf-8")
    return emit(args, res, f"опубликована версия {res['version']} отчёта {rid}; фрагменты встраивания — "
                           f"{ws.dot / 'embed.md'}\n\n{e['web_component']}")


def cmd_versions(args) -> int:
    ws = find_workspace()
    rows = ws.client().get(f"/v1/author/reports/{_q(ws.report_id())}/versions")
    return emit(args, rows, "\n".join(
        f"{v['version']:>3}  {v['status']:<9} {v['source'] or '-':<8} {v['author'] or '-'}:{v['key_id'] or '-'}  "
        f"{v['created_at']}  {v['hash'][:12]}" for v in rows) or "версий нет")


def cmd_pull(args) -> int:
    ws = find_workspace()
    n = "published" if args.version is None else str(int(args.version))
    res = ws.client().get(f"/v1/author/reports/{_q(args.rid)}/versions/{n}/files")
    written = []
    for rel, b64 in sorted(res["files"].items()):
        target = (ws.root / rel).resolve()
        if ws.root.resolve() not in target.parents:
            raise Fail("bad_request", f"путь файла вне рабочего пространства: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(b64))
        written.append(rel)
    out = {"ok": True, "report": args.rid, "version": res["version"], "hash": res["hash"], "files": written}
    return emit(args, out, f"версия {res['version']} отчёта {args.rid}: файлов {len(written)}")


# --- doctor (R25) ---------------------------------------------------------------------------------------------

def _semver(s) -> tuple | None:
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", str(s or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def cmd_doctor(args) -> int:
    ws = find_workspace()
    problems, info = [], {"cli": __version__, "kit": ws.conf.get("kit_version"), "api": ws.api,
                          "installation": ws.installation, "settings": str(settings_dir())}
    if info["kit"] != __version__:
        problems.append(f"комплект {info['kit']} ≠ CLI {__version__}: report init --upgrade")
    c = Client(ws.api, None)
    health = c.get("/health")
    info["service"] = {"version": health.get("version"), "engine_version": health.get("engine_version"),
                       "api": health.get("api")}
    if health.get("engine_version") != __version__:
        problems.append(f"механизм сервиса {health.get('engine_version')} ≠ CLI {__version__}: обновите колесо "
                        f"со страницы {ws.api}/author/")
    spec = c.get("/openapi.yaml", raw=True).decode("utf-8", "replace")
    m = re.search(r"^info:\s*\n(?:[ \t]+.*\n)*?[ \t]+version:\s*['\"]?([0-9][^'\"\s]*)", spec, re.M)
    contract = m.group(1) if m else None
    info["service"]["contract"] = contract
    sv = _semver(contract)
    if sv is None or sv[0] != SERVICE_API[0] or sv[1] < SERVICE_API[1]:
        problems.append(f"контракт сервиса {contract} — CLI ждёт {SERVICE_API[0]}.{SERVICE_API[1]}+")
    try:
        who = ws.client().get("/v1/author/whoami")
        info["key"] = {"author": who.get("author"), "key_id": who.get("key_id"), "expires": who.get("expires")}
    except Fail as e:
        info["key"] = {"error": e.message}
    res = {"ok": not problems, "code": "version_mismatch" if problems else None, "problems": problems, **info}
    text = "\n".join([f"CLI {__version__}, комплект {info['kit']}, сервис {info['service']}",
                      *(f"  расхождение: {p}" for p in problems)] or [])
    return emit(args, res, text + ("" if problems else "\nвсё согласовано"), 1 if problems else 0)


# --- самоописание (R28) ---------------------------------------------------------------------------------------

FACT_KEYS = {
    "compare": ["<as>.current", "<as>.previous", "<as>.delta", "<as>.delta_pct"],
    "decompose": ["additive: <as>.delta, <as>.contrib.<элемент>, <as>.share.<элемент>",
                  "kitagawa: <as>.delta, <as>.mix, <as>.rate",
                  "lmdi: <as>.delta, <as>.effect.<множитель>"],
    "top_contributors": ["<as>.contrib.<элемент>", "<as>.share.<элемент>", "<as>.rank_up.<элемент>",
                         "<as>.rank_down.<элемент>"],
    "trend": ["<as>.direction", "<as>.slope", "<as>.acceleration"],
}


def cmd_tools(args) -> int:
    from .stdtools import DESCRIPTIONS, SCHEMAS
    rows = [{"name": n, "description": DESCRIPTIONS.get(n, ""), "args": SCHEMAS[n], "facts": FACT_KEYS.get(n, [])}
            for n in sorted(SCHEMAS)]
    return emit(args, rows, "\n".join(f"{r['name']}: {r['description']}\n  аргументы: "
                                      f"{', '.join(r['args']['properties'])}; обязательные: "
                                      f"{', '.join(r['args']['required']) or '-'}\n  факты: {'; '.join(r['facts'])}"
                                      for r in rows))


def cmd_presets(args) -> int:
    from . import defaults
    from .validate import BLOCK_TYPES
    res = {"claim_kinds": defaults.KIND_PRESETS, "predicates": sorted(defaults.PREDICATES),
           "direction": defaults.DIRECTION, "share": defaults.SHARE, "layouts": defaults.LAYOUTS,
           "blocks": sorted(BLOCK_TYPES), "theme": defaults.THEME, "steps": defaults.STEPS,
           "causal_lexicon": defaults.CAUSAL_LEXICON, "checks": defaults.CHECKS}
    text = "\n".join([f"типы утверждений: {', '.join(res['claim_kinds'])}",
                      f"предикаты: {', '.join(res['predicates'])}", f"макеты: {', '.join(res['layouts'])}",
                      f"блоки: {', '.join(res['blocks'])}", f"тема: {res['theme']}"])
    return emit(args, res, text)


def cmd_schema(args) -> int:
    f = Path(__file__).resolve().parent / "schemas" / f"{args.kind}.schema.json"
    schema = json.loads(f.read_text(encoding="utf-8"))
    print(json.dumps(schema, ensure_ascii=False, indent=None if args.json else 1))
    return 0


def cmd_explain(args) -> int:
    from .codes import explain
    e = explain(args.code)
    if e is None:
        raise Fail("usage", f"код {args.code} неизвестен: список — references/errors.md скилла")
    return emit(args, e, f"{e['code']}: {e['cause']}\n  что править: {e['fix']}")


# --- регистрация команд ---------------------------------------------------------------------------------------

def guarded(fn):
    def run(args) -> int:
        try:
            return fn(args)
        except Fail as f:
            return emit_fail(args, f)
    return run


def add_commands(sub) -> None:
    def cmd(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--json", action="store_true", help="один объект JSON в stdout")
        s.set_defaults(fn=guarded(fn))
        return s

    s = cmd("init", cmd_init, "создать рабочее пространство автора (комплект знаний, связь с инсталляцией)")
    s.add_argument("dir", help="каталог рабочего пространства")
    s.add_argument("--api", help="адрес сервиса отчётов")
    s.add_argument("--installation", help="id инсталляции")
    s.add_argument("--upgrade", action="store_true", help="обновить комплект знаний, не трогая файлы пакета")
    s = cmd("login", cmd_login, "сохранить ключ автора (из stdin) в каталоге настроек")
    s.add_argument("--api")
    s.add_argument("--installation")
    s = cmd("logout", cmd_logout, "удалить сохранённый ключ автора")
    s.add_argument("--api")
    s.add_argument("--installation")
    cmd("whoami", cmd_whoami, "автор, ключ, права, отчёты, источники, срок ключа")
    cmd("sources", cmd_sources, "источники данных, открытые ключу, и их схемы")
    s = cmd("tables", cmd_tables, "таблицы и представления источника")
    s.add_argument("source", help="имя источника из report sources")
    s = cmd("profile", cmd_profile, "сводки таблицы без значений: строки, пустые, min/max, различные")
    s.add_argument("source", help="имя источника")
    s.add_argument("table", help="схема.таблица")
    s.add_argument("--column", help="только этот столбец")
    s = cmd("pull", cmd_pull, "файлы боевой (или --version) версии отчёта в рабочее пространство")
    s.add_argument("rid", help="id отчёта")
    s.add_argument("--version", type=int, help="номер версии")
    s = cmd("draft", cmd_draft, "черновик в сервисе: проверка, прогон, PNG листов и lint → .report/drafts/<n>/")
    s.add_argument("--case", help="контрольный случай из report.yaml → cases")
    s.add_argument("--params", help="параметры прогона: JSON или файл")
    s = cmd("status", cmd_status, "итог последнего черновика (дочитать после обрыва)")
    s.add_argument("--draft", help="draft_id (по умолчанию — последний)")
    s.add_argument("--no-wait", action="store_true", help="не ждать окончания прогона")
    s = cmd("open", cmd_open, "открыть страницу черновика в браузере по одноразовому коду")
    s.add_argument("--version", type=int, help="последний черновик этой версии")
    s.add_argument("--draft", help="точный черновик по draft_id")
    s = cmd("publish", cmd_publish, "сделать версию боевой (по умолчанию — последнего черновика)")
    s.add_argument("--version", type=int, help="номер версии (откат — прежний номер)")
    cmd("versions", cmd_versions, "версии отчёта: статус, источник, автор, итог проверок")
    cmd("doctor", cmd_doctor, "сверить версии CLI, комплекта знаний и сервиса")
    cmd("tools", cmd_tools, "стандартные тулы: аргументы и ключи фактов")
    cmd("presets", cmd_presets, "типы утверждений, предикаты, макеты, блоки, тема по умолчанию")
    s = cmd("schema", cmd_schema, "JSON Schema файлов пакета и документа")
    s.add_argument("kind", choices=["report", "dataset", "document"])
    s = cmd("explain", cmd_explain, "код ошибки → причина и что править")
    s.add_argument("code")
