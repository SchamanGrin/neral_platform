"""Набор приёмки `author-workspace`: ключи автора в конфиге инсталляции, рабочее пространство и CLI `report` автора.

Сервис — тот же чёрный ящик, что в наборе `reports-service` (`rs_kit.Service`: процессы `migrate | api | worker` из
рабочего дерева, база и источник — Postgres теста, модель — заглушка). Автор видит только CLI `report` и ключ:
у процесса CLI свой `HOME` (файл ключей `~/.config/neral-reports/`), DSN и ключа модели в его окружении нет.

Отчёт автора — `author_sales` (пакет набора с другим `id`): отчёт `sales_change` ведёт каталог `packages_dir`, его
черновик — `409 report_owned_by_directory` (R19).
"""

import base64
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

from lib.reports_cli import CliResult, base_env, cli_path
from lib.sh import register_secret, step
from lib import llm_stub as ls
from report_engine_pkgs import SCOPE_T1, T1, Package, by_ref, good_write
from rs_kit import INSTALLATION, Service, service_package

AUTHOR_REPORT = "author_sales"
PKG_FILES = ("report.yaml", "dataset.yaml", "methodology.md", "queries.sql", "tools.py")
KIT = ("AGENTS.md", "CLAUDE.md")
SKILL = "create-ai-report"
REFERENCES = ("cli", "data", "semantics", "method", "design", "code", "errors")


def author_package(rid: str = AUTHOR_REPORT) -> Package:
    p = service_package().copy()
    p.files["report.yaml"]["id"] = rid
    p.files["report.yaml"]["gateway_key"] = f"e2e/{rid}"
    return p


def lint_package(rid: str = AUTHOR_REPORT) -> Package:
    """Пакет, у которого KPI переполняет лист: `lint` даёт `overflow` с id блока `kpi_total` (A8)."""
    p = author_package(rid)
    p.files["report.yaml"]["layout"]["sections"][0]["blocks"][0]["id"] = "kpi_total"
    p.files["print.css"] = '[data-block-id="kpi_total"] { height: 400mm; }\n'
    return p


def pack_files(root: Path, names=PKG_FILES) -> dict[str, str]:
    """Файлы пакета для `POST /v1/author/drafts` — как их шлёт CLI (base64)."""
    return {n: base64.b64encode((root / n).read_bytes()).decode() for n in names if (root / n).exists()}


def _total_write(facts: list[dict]) -> dict:
    """Ответ шага write только по итогу — для области t2 (там нет сегмента B, падение суммы)."""
    delta, cur = by_ref(facts, "total.delta"), by_ref(facts, "total.current")
    return {"claims": [{"metric": "amount", "direction": "down", "share": None, "kind": "change",
                        "fact_ids": [delta["id"]], "rule": None}],
            "sections": [{"slot": "summary", "paragraphs": [
                {"text": f"Сумма снизилась на {{{{{delta['id']}}}}} и составила {{{{{cur['id']}}}}}.",
                 "claims": [0]}]},
                         {"slot": "drivers", "paragraphs": [{"text": "Сумма снизилась в сегменте A.", "claims": [0]}]}]}


def by_area(req: ls.Request) -> ls.Reply:
    """Заглушка модели, верная для обеих областей (t1 и t2)."""
    if req.step == "write":
        facts = req.facts()
        has_b = any(f.get("ref") == "by_segment.contrib.B" for f in facts)
        return ls.answer(good_write(facts) if has_b else _total_write(facts))
    return ls.text("Дополнительных срезов не нужно.")


def new_key() -> str:
    k = "ak-e2e-" + secrets.token_hex(32)                        # ≥ 32 случайных байт (R6)
    register_secret(k)
    return k


class AuthorService(Service):
    """Сервис с разделом `authors` конфига: ключи задаются до старта (хэш — в окружении процессов)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.author_keys: dict[str, str] = {}
        self.installation["authors"] = {}
        self.installation["drafts_ttl_days"] = 30

    def add_author(self, name: str, rights=("draft", "publish"), reports=("*",), sources=("main",),
                   scope: dict | None = None, expires: str | None = None) -> str:
        """Автор с одним ключом `k1` (R6: права — у автора, срок — у ключа). Ключ — в `author_keys[name]`."""
        self.installation["authors"][name] = {
            "rights": list(rights), "reports": list(reports), "sources": list(sources),
            "scope": SCOPE_T1 if scope is None else scope, "keys": {},
        }
        return self.add_key(name, "k1", expires)

    def add_key(self, author: str, key_id: str, expires: str | None = None) -> str:
        """Ещё один ключ автора (ротация); до `start()` — в конфиг, после — `write_installation` + `hup`."""
        key = new_key()
        env = f"REPORTS_AUTHOR_{author.upper()}_{key_id.upper()}_SHA256"
        self.env_extra[env] = hashlib.sha256(key.encode()).hexdigest()
        self.installation["authors"][author]["keys"][key_id] = {
            "sha256_env": env, "expires": expires or (date.today() + timedelta(days=90)).isoformat()}
        self.author_keys.setdefault(author, key)
        self.author_keys[f"{author}/{key_id}"] = key
        return key

    def remove_author(self, name: str) -> None:
        """Отзыв автора — удаление записи из конфига (R6); процессы не перезапускаются."""
        authors = dict(self.installation["authors"])
        authors.pop(name)
        self.write_installation(authors=authors)

    def remove_key(self, author: str, key_id: str) -> None:
        """Отзыв одного ключа автора (ротация, R6)."""
        authors = json.loads(json.dumps(self.installation["authors"]))
        authors[author]["keys"].pop(key_id)
        self.write_installation(authors=authors)

    def hup(self) -> None:
        """Сигнал перечитать конфиг (R7) — `api` и исполнителям."""
        import signal
        for p in [self.api_proc, *self.workers]:
            if p and p.poll() is None:
                os.kill(p.pid, signal.SIGHUP)

    def author_client(self, name: str = "owner") -> httpx.Client:
        return httpx.Client(base_url=self.url, headers={"Authorization": f"Bearer {self.author_keys[name]}"},
                            timeout=30)

    def masked(self, text: str) -> str:
        text = super().masked(text)
        for k in self.author_keys.values():
            text = text.replace(k, "***")
        return text

    def run_of(self, run_id: str) -> dict:
        with self.client(server_key=True) as c:
            r = c.get(f"/v1/runs/{run_id}")
        assert r.status_code == 200, f"GET run {run_id}: {r.status_code} {r.text}"
        return r.json()


class Workspace:
    """Рабочее пространство автора и вызовы CLI в нём. `HOME` — свой: файл ключей не смешивается с машиной."""

    def __init__(self, svc: AuthorService, tmp: Path, key_name: str | None = "owner", name: str = "ws"):
        self.svc = svc
        self.root = tmp / name
        self.home = tmp / f"{name}-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.key = svc.author_keys.get(key_name) if key_name else None
        self.browser_log = tmp / f"{name}-browser.txt"

    def env(self, token: bool = True, **extra) -> dict[str, str]:
        browser = self.home / "browser.sh"                          # `report open` → адрес в файл, без браузера
        if not browser.exists():
            browser.write_text(f"#!/bin/sh\necho \"$1\" >> '{self.browser_log}'\n")
            browser.chmod(0o755)
        extra = {"REPORT_TOKEN": self.key if token else None, **extra}     # свой REPORT_TOKEN вызова сильнее
        return base_env(HOME=str(self.home), BROWSER=str(browser), **extra)

    def cli(self, *args: str, token: bool = True, cwd: Path | None = None, input: str | None = None,
            timeout: int = 300, env: dict | None = None) -> CliResult:
        exe = cli_path()
        if not exe.exists():
            raise AssertionError(f"нет CLI {exe}: модуль не установлен (`make venv` в neral-reports)")
        cwd = cwd or (self.root if self.root.exists() else self.root.parent)
        step("report %s", " ".join(args))
        p = subprocess.run([str(exe), *args], env=env or self.env(token), cwd=cwd, capture_output=True, text=True,
                           input=input, timeout=timeout)
        return CliResult(list(args), p.returncode, p.stdout, p.stderr)

    def init(self, *extra: str) -> CliResult:
        r = self.cli("init", str(self.root), "--api", self.svc.url, "--installation", INSTALLATION, *extra,
                     cwd=self.root.parent)
        assert r.code == 0, self.svc.masked(r.describe())
        return r

    def put_package(self, pkg: Package | None = None) -> None:
        (pkg or author_package()).write(self.root)

    def draft(self, *extra: str, ok: bool = True) -> CliResult:
        r = self.cli("draft", "--json", *extra)
        if ok:
            assert r.code == 0, self.svc.masked(r.describe()) + "\n" + self.svc.logs()
        return r

    def drafts_dir(self, n: int) -> Path:
        return self.root / ".report" / "drafts" / str(n)

    def opened_urls(self) -> list[str]:
        return self.browser_log.read_text().split() if self.browser_log.exists() else []

    def files_hash(self, names=PKG_FILES) -> str:
        h = hashlib.sha256()
        for n in names:
            p = self.root / n
            if p.exists():
                h.update(n.encode() + b"\0" + p.read_bytes())
        return h.hexdigest()


def tree_text(root: Path) -> str:
    """Всё текстовое содержимое каталога — для поиска утечек ключа."""
    out = []
    for p in root.rglob("*"):
        if p.is_file():
            out.append(p.read_bytes().decode("utf-8", "replace"))
    return "\n".join(out)


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def wait_until(fn, timeout: float, what: str, every: float = 1.0):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"не дождались: {what} за {timeout} с; последнее: {last!r}")


def runs_total(svc: Service) -> int:
    return int(svc.db.sql("SELECT count(*) FROM reports.run"))


def package_hash_of_host_run(svc: Service, report: str = AUTHOR_REPORT) -> str:
    """Хост запускает отчёт токеном встраивания (как виджет) → хэш пакета в документе."""
    from rs_kit import document_id
    with svc.client(svc.token()) as c:
        run = svc.run_ok(c, report=report, params=T1)
        r = c.get(f"/v1/documents/{document_id(run)}/versions/1")
        assert r.status_code == 200, r.text
        doc = r.json().get("document", r.json())
        return doc["report"]["package_hash"]


def python_exe() -> str:
    return sys.executable


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)
