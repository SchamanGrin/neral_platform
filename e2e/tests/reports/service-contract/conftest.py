"""Фикстуры приёмки service-contract: площадка-тестовый сервер, источник для инсталляции, выкаченный базовый тег.

Наборы `reports-service` (пакеты, роль-читатель) и `report-engine` (данные) — каталоги-соседи, без хоста.
"""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))                                   # каталоги с дефисом — не пакеты
sys.path.insert(0, str(HERE.parent / "reports-service"))
sys.path.insert(0, str(HERE.parent / "report-engine"))

from lib.pg import PgServer  # noqa: E402
from lib.sh import run, step  # noqa: E402
from report_engine_pkgs import DATA_SQL  # noqa: E402
from rs_kit import reader_dsn  # noqa: E402
from sc_kit import Platform, remove_derived, reports_tag  # noqa: E402


@pytest.fixture(scope="module")
def tag() -> str:
    return reports_tag()


@pytest.fixture(autouse=True)
def _derived_images():
    """Образы-наследники теста удаляются после него (stand-speed R13)."""
    yield
    remove_derived()


@pytest.fixture
def platform_factory(tmp_path):
    made: list[Platform] = []

    def make(data: str = "dir", edge: bool = True) -> Platform:
        p = Platform(tmp_path / f"p{len(made)}", data, edge)
        made.append(p)
        return p

    yield make
    for p in made:
        p.remove()


def _source_for(p: Platform, pg: PgServer) -> str:
    """База-источник с данными набора и ролью только на чтение; адрес — в сети тестового сервера (как Versity)."""
    step("источник: база с данными набора и ролью только на чтение, в сети тестового сервера")
    db = pg.create_db()
    db.sql(DATA_SQL)
    dsn, _ = reader_dsn(db)
    run(["docker", "network", "connect", p.host.network, pg.name])
    info = json.loads(run(["docker", "inspect", pg.name]).out)[0]
    ip = info["NetworkSettings"]["Networks"][p.host.network]["IPAddress"]
    return dsn.replace(f"@127.0.0.1:{pg.port}/", f"@{ip}:5432/")


@pytest.fixture(scope="module")
def deployed(tmp_path_factory, tag):
    """Площадка с выкаченным базовым тегом и инсталляцией public: (площадка, результат make deploy)."""
    tmp = tmp_path_factory.mktemp("deployed")
    p = Platform(tmp / "p")
    pg = PgServer().start()
    try:
        p.write_config(_source_for(p, pg))
        yield p, p.deploy(tag)
    finally:
        run(["docker", "network", "disconnect", "-f", p.host.network, pg.name], check=False)
        pg.stop()
        p.remove()
