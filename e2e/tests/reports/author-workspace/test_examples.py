"""Образцы комплекта и контракт ручек автора (A26; R24).

Образцы идут на тестовых данных модуля: тест загружает в источник `examples/<образец>/data.sql` (спека R30 —
«на его тестовых данных»), отчёт каждого образца публикуется под своим id. Ответы модели под чужую методику заглушка
не знает, поэтому код 0 по образцам проверяется против настоящей модели (`live`, по команде владельца); без неё —
только то, что сервис принимает пакет образца (проверка `validate`, версия создана).
"""

import os
import re
import shutil

import httpx
import pytest

from aw_kit import Workspace
from lib.sh import step
from rs_kit import role_of

pytestmark = pytest.mark.local

AUTHOR_PATHS = ("/v1/author/whoami", "/v1/author/sources", "/v1/author/sources/{name}/tables",
                "/v1/author/sources/{name}/tables/{table}", "/v1/author/drafts", "/v1/author/drafts/{draft_id}",
                "/v1/author/drafts/{draft_id}/events", "/v1/author/drafts/{draft_id}/artifacts/{name}",
                "/v1/author/drafts/{draft_id}/pages/{n}.png", "/v1/author/reports/{report}/versions",
                "/v1/author/reports/{report}/versions/{n}/files", "/v1/author/reports/{report}:publish")


def _examples(svc, tmp_path) -> tuple[Workspace, list]:
    w = Workspace(svc, tmp_path, name="ws-kit")
    w.init()
    ex = sorted(p for p in (w.root / "examples").iterdir() if p.is_dir())
    assert len(ex) >= 2, f"образцов: {len(ex)}"
    return w, ex


def _example_ws(svc, tmp_path, ex) -> Workspace:
    data = ex / "data.sql"
    assert data.is_file(), f"у образца {ex.name} нет data.sql — данные для прогона черновика"
    sql = data.read_text()
    schemas = set(re.findall(r"CREATE SCHEMA (?:IF NOT EXISTS )?(\w+)", sql, re.I))
    for schema in schemas:
        svc.source_db.sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    svc.source_db.sql(sql)
    role = role_of(svc.source_dsn)
    for schema in schemas:                                         # роль источника — только чтение (R4)
        svc.source_db.sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}; "
                          f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}")
    src = svc.installation["sources"]["main"]
    if not schemas <= set(src["schemas"]):                         # схемы образца — в конфиг, перечитать (R7)
        src["schemas"] = sorted(set(src["schemas"]) | schemas)
        svc.write_installation()
        svc.hup()
    w = Workspace(svc, tmp_path, name=f"ws-{ex.name}")
    w.init()
    for f in ex.iterdir():
        if f.name not in ("README.md", "data.sql"):
            (shutil.copytree if f.is_dir() else shutil.copy)(f, w.root / f.name)
    return w


def test_T28_examples_accepted(author_service, tmp_path):
    """A26 (R30), без модели: пакет каждого образца проходит проверку сервиса — ошибок `validate` нет, версия есть;
    README образца объясняет методику; частностей хоста нет."""
    svc = author_service()
    svc.start()
    _, examples = _examples(svc, tmp_path)
    for ex in examples:
        readme = (ex / "README.md").read_text()
        assert len(readme.splitlines()) >= 3, f"README образца {ex.name} пуст"
        for bad in ("Ауреви", "aurevia", "Neral demo"):
            assert bad.lower() not in readme.lower(), f"частность хоста в образце {ex.name}"
        step("образец %s", ex.name)
        w = _example_ws(svc, tmp_path, ex)
        d = w.cli("draft", "--json")
        assert d.code != 2 and not d.json.get("errors") and d.json.get("version"), svc.masked(d.describe())


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("E2E_LIVE") != "1", reason="платный прогон — только по команде владельца (E2E_LIVE=1)")
def test_T29_examples_draft_live(author_service, tmp_path):
    """A26 (R30): каждый образец проходит `report draft` с кодом 0 против настоящей модели."""
    key, base = os.environ.get("LLM_API_KEY"), os.environ.get("LLM_BASE_URL")
    if not key:
        pytest.fail("нужен LLM_API_KEY", pytrace=False)
    svc = author_service()
    svc.llm_key = key
    if base:
        svc.env_extra["LLM_BASE_URL"] = base
    svc.start()
    _, examples = _examples(svc, tmp_path)
    for ex in examples:
        w = _example_ws(svc, tmp_path, ex)
        d = w.cli("draft", "--json", timeout=900)
        assert d.code == 0, svc.masked(d.describe())


def test_T39_openapi_author_paths(asvc):
    """R24: новые ручки — в `service/openapi.yaml` (минорная версия контракта сервиса выше 1.0)."""
    spec = httpx.get(asvc.url + "/openapi.yaml").text
    missing = [p for p in AUTHOR_PATHS if not re.search(r"^\s+" + re.escape(re.sub(r"\{[^}]+\}", "{X}", p))
                                                        .replace(re.escape("{X}"), r"\{[^}]+\}") + r":\s*$",
                                                        spec, re.M)]
    assert not missing, f"в openapi нет ручек автора: {missing}"
    ver = re.search(r"^\s+version:\s*['\"]?(\d+)\.(\d+)\.(\d+)", spec, re.M)
    assert ver and int(ver.group(1)) == 1 and int(ver.group(2)) >= 1, f"версия контракта: {ver and ver.group(0)}"
