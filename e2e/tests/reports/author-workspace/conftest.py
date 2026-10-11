"""Фикстуры приёмки `author-workspace`: сервис с ключами автора, рабочее пространство автора.

Пакет и данные — синтетика набора `report-engine`, сервис и заглушка модели — набор `reports-service` (каталоги-соседи),
без хоста.
"""

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))                                   # каталоги с дефисом — не пакеты
sys.path.insert(0, str(HERE.parent / "reports-service"))
sys.path.insert(0, str(HERE.parent / "report-engine"))

from lib import llm_stub as ls  # noqa: E402
from lib.pg import PgServer  # noqa: E402
from aw_kit import AuthorService, Workspace  # noqa: E402
from report_engine_pkgs import DATA_SQL  # noqa: E402
from rs_kit import default_scenario  # noqa: E402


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
def author_service(tmp_path, pg, source_db, llm):
    """Фабрика: сервис с ключом `owner` (draft + publish, все отчёты, источник main, область t1).

    Тест добавляет свои ключи (`add_author`) до `start()`."""
    made: list[AuthorService] = []

    def make(scenario=default_scenario, **kw) -> AuthorService:
        s = AuthorService(tmp_path / f"svc{len(made)}", pg, source_db, llm(scenario), **kw)
        s.add_author("owner")
        made.append(s)
        return s

    yield make
    for s in made:
        s.stop()


@pytest.fixture
def asvc(author_service) -> AuthorService:
    return author_service().start()


@pytest.fixture
def ws(asvc, tmp_path) -> Workspace:
    """Рабочее пространство после `report init` с пакетом `author_sales` и ключом `owner` в `REPORT_TOKEN`."""
    w = Workspace(asvc, tmp_path)
    w.init()
    w.put_package()
    return w
