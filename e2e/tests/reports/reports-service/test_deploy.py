"""М4: выкатка `make deploy` на тестовый сервер — дымовые проверки, откат сломанного образа (A28).

Тестовый сервер — `lib/fakehost` из сквозных тестов шлюза (`test/infra-deploy`, Docker-in-Docker с SSH): выкатка
`reports` — копия схемы шлюза (R35). Тесту нужен сервер с каталогом данных `/srv/reports` — параметр `data_dir`
у `FakeHost`; до влива `test/infra-deploy` в `main` тест падает с указанием на эту зависимость.
"""

import os
import ssl
import subprocess
from pathlib import Path

import httpx
import pytest

from rs_stand import reports_tag, sh

pytestmark = [pytest.mark.local, pytest.mark.destructive]


@pytest.fixture
def fakehost(tmp_path):
    try:
        from lib.fakehost import FakeHost
    except ImportError:
        pytest.fail("нет lib/fakehost: тестовый сервер приходит с веткой test/infra-deploy neral-e2e — "
                    "влить её в main до прогона A28", pytrace=False)
    try:
        host = FakeHost(tmp_path, "ok", data_dir="/srv/reports")
    except TypeError:
        pytest.fail("FakeHost без параметра data_dir: обобщить тестовый сервер под /srv/reports", pytrace=False)
    yield host
    host.remove()


def _env(host, tag: str) -> dict:
    s3_access, s3_secret = "e2e" + os.urandom(4).hex(), os.urandom(16).hex()
    endpoint = host.start_versity(s3_access, s3_secret)
    return {**host.deploy_env(), "REPORTS_TAG": tag, "ACME_EMAIL": "e2e@example.org", "S3_ENDPOINT": endpoint,
            "S3_REGION": "us-east-1", "S3_ACCESS_KEY": s3_access, "S3_SECRET_KEY": s3_secret,
            "S3_BUCKET_SNAPSHOT": "reports-snapshots", "PGPASSWORD": os.urandom(12).hex(),
            "LLM_API_KEY": "sk-e2e-deploy", "LLM_BASE_URL": "http://127.0.0.1:9/v1"}


def _health(host) -> dict:
    ctx = ssl.create_default_context(cafile=str(host.root_ca()))
    with httpx.Client(base_url=f"https://localhost:{host.https_port}", verify=ctx, timeout=10) as c:
        r = c.get("/health")
        assert r.status_code == 200, r.text
        return r.json()


def _broken_image(tag: str, tmp: Path) -> str:
    """Образ, который стартует и сразу падает: выкатка должна откатиться."""
    bad = f"{tag}-broken"
    (tmp / "Dockerfile").write_text(f'FROM neral-reports/service:{tag}\nENTRYPOINT ["false"]\n')
    sh(["docker", "build", "-q", "-t", f"neral-reports/service:{bad}", str(tmp)])  # без скачивания: основа локальна
    return bad


def test_T52_deploy_smoke_and_rollback(fakehost, tmp_path):
    repo = Path(os.environ["REPORTS_REPO"]).resolve()
    tag = reports_tag()
    env = _env(fakehost, tag)
    r = subprocess.run(["make", "deploy"], cwd=repo, env={**os.environ, **env}, capture_output=True, text=True,
                       timeout=1800)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    assert _health(fakehost)["version"] == tag
    bad = _broken_image(tag, tmp_path)
    r = subprocess.run(["make", "deploy"], cwd=repo, env={**os.environ, **env, "REPORTS_TAG": bad},
                       capture_output=True, text=True, timeout=1800)
    assert r.returncode != 0, "выкатка сломанного образа завершилась успехом"
    assert _health(fakehost)["version"] == tag, "после отката отвечает не прежняя версия"
