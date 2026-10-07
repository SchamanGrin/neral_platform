"""Фикстуры приёмки `report-engine`: Postgres теста, заглушка модели, исполнитель CLI."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))  # каталог с дефисом — не пакет; модули набора берутся отсюда

from lib import llm_stub as ls  # noqa: E402
from lib.pg import PgServer  # noqa: E402
from report_engine_kit import Runner, default_scenario  # noqa: E402
from report_engine_pkgs import DATA_SQL  # noqa: E402


@pytest.fixture(scope="session")
def pg():
    s = PgServer().start()
    yield s
    s.stop()


@pytest.fixture
def db(pg):
    d = pg.create_db()
    d.sql(DATA_SQL)
    return d


@pytest.fixture
def llm():
    stubs: list[ls.LLMStub] = []

    def make(scenario=default_scenario) -> ls.LLMStub:
        s = ls.LLMStub(scenario).start()
        stubs.append(s)
        return s

    yield make
    for s in stubs:
        s.stop()


@pytest.fixture
def runner(tmp_path, db, llm) -> Runner:
    return Runner(tmp_path, db, llm())
