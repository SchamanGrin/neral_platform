"""Набор приёмки `report-engine`: окружение CLI, запуск `report run / replay`, сценарий модели по умолчанию."""

import json
import secrets
from pathlib import Path

from lib import llm_stub as ls
from lib import reports_cli as rc
from report_engine_pkgs import SCOPE_T1, T1, good_write, sales_package

DSN_ENV = "E2E_SOURCE_DSN"


def default_scenario(req: ls.Request) -> ls.Reply:
    if req.step == "write":
        return ls.answer(good_write(req.facts()))
    return ls.text("Дополнительных срезов не нужно.")


class Runner:
    """Пакет во временном каталоге, конфиг источника и окружение CLI для одного теста."""

    def __init__(self, tmp: Path, db, stub: ls.LLMStub | None):
        self.tmp = tmp
        self.db = db
        self.stub = stub
        self.key = "sk-e2e-" + secrets.token_hex(16)
        self.env_extra: dict[str, str] = {}
        self.schemas = ["data"]
        self.limits = {"statement_timeout_ms": 10000, "max_rows": 10000, "max_bytes": 10_000_000}
        self._n = 0

    def env(self, **override) -> dict[str, str]:
        e = {"LLM_API_KEY": self.key, "LLM_TIMEOUT_S": "30"}
        if self.stub:
            e["LLM_BASE_URL"] = self.stub.base_url
        if self.db is not None:
            e[DSN_ENV] = self.db.dsn
        try:
            from lib.chrome import find_chrome
            e["REPORTS_CHROME"] = str(find_chrome())
        except RuntimeError:
            pass
        e.update(self.env_extra)
        e.update(override)
        return rc.base_env(**{k: v for k, v in e.items() if v is not None})

    def source_file(self, dsn_env: str = DSN_ENV) -> Path:
        p = self.tmp / "source.yaml"
        p.write_text(json.dumps({"dsn_env": dsn_env, "schemas": self.schemas, **self.limits}), encoding="utf-8")
        return p

    def package(self, pkg=None, name: str = "pkg") -> Path:
        return (pkg or sales_package()).write(self.tmp / name)

    def out_dir(self) -> Path:
        self._n += 1
        return self.tmp / f"out{self._n}"

    def run(self, pkg_dir: Path, params=T1, scope=SCOPE_T1, out: Path | None = None, cwd: Path | None = None,
            env: dict | None = None, extra: list[str] | None = None, timeout: int = 300):
        out = out or self.out_dir()
        args = ["run", str(pkg_dir), "--params", json.dumps(params), "--scope", json.dumps(scope),
                "--source", str(self.source_file()), "--out", str(out), "--json", *(extra or [])]
        r = rc.run(args, env if env is not None else self.env(), cwd or self.tmp, timeout)
        r.outdir = out
        return r

    def replay(self, pkg_dir: Path, snapshot: Path, out: Path | None = None, env: dict | None = None):
        out = out or self.out_dir()
        args = ["replay", str(pkg_dir), "--snapshot", str(snapshot), "--source", str(self.source_file()),
                "--out", str(out), "--json"]
        r = rc.run(args, env if env is not None else self.env(), self.tmp)
        r.outdir = out
        return r

    def cli(self, *args: str, env: dict | None = None, cwd: Path | None = None):
        return rc.run(list(args), env if env is not None else self.env(), cwd or self.tmp)



def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def trace_of(r) -> dict:
    return load(r.outdir / "trace.json")
