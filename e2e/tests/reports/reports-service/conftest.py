"""Фикстуры приёмки `reports-service`: Postgres теста, источник с данными, заглушка модели, сервис из рабочего дерева.

Пакет и данные — синтетика набора `report-engine` (каталог-сосед), без хоста.
"""

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))                                   # каталоги с дефисом — не пакеты
sys.path.insert(0, str(HERE.parent / "report-engine"))

from lib import llm_stub as ls  # noqa: E402
from lib.pg import PgServer  # noqa: E402
from report_engine_pkgs import DATA_SQL  # noqa: E402
from rs_kit import Service, default_scenario  # noqa: E402


@pytest.fixture(scope="session")
def pg():
    s = PgServer().start()
    yield s
    s.stop()


@pytest.fixture
def source_db(pg):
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
def service_factory(tmp_path, pg, source_db, llm):
    made: list[Service] = []

    def make(scenario=default_scenario, **kw) -> Service:
        s = Service(tmp_path / f"svc{len(made)}", pg, source_db, llm(scenario), **kw)
        made.append(s)
        return s

    yield make
    for s in made:
        s.stop()


@pytest.fixture
def svc(service_factory) -> Service:
    """Сервис с инсталляцией по умолчанию, одним исполнителем и опубликованным пакетом `sales_change`."""
    return service_factory().start()
