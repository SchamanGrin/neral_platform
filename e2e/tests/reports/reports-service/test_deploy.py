"""М4: выкатка `make deploy` на тестовый сервер — дымовые проверки, откат сломанного образа (A28).

Тестовый сервер — общий `lib/fakehost` (Docker-in-Docker с SSH, скопирован из `test/infra-deploy` шлюза и обобщён:
каталог данных `data_dir`, префикс переменных выкатки); выкатка `reports` — копия схемы шлюза (R35). Образ тестового
сервера собирается по команде владельца.
"""

import os
import ssl
import subprocess
from pathlib import Path

import httpx
import pytest

from lib import fakehost as fh
from rs_stand import reports_tag, sh

pytestmark = [pytest.mark.local, pytest.mark.destructive]


@pytest.fixture
def fakehost(tmp_path):
    if not fh.image_exists():
        pytest.fail(f"нет образа тестового сервера {fh.IMAGE}: сборка — по команде владельца "
                    f"(`docker build -t {fh.IMAGE} lib/fakehost`, основа docker:29-dind)", pytrace=False)
    host = fh.FakeHost(tmp_path, "ok", data_dir="/srv/reports")
    yield host
    host.remove()


def _env(host, tag: str) -> dict:
    s3_access, s3_secret = "e2e" + os.urandom(4).hex(), os.urandom(16).hex()
    endpoint = host.start_versity(s3_access, s3_secret)
    return {**host.deploy_env(service="REPORTS"), "REPORTS_TAG": tag, "ACME_EMAIL": "e2e@example.org", "S3_ENDPOINT": endpoint,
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


@pytest.mark.skip(reason="заменён задачей service-contract (T1, T6, T7 tests/reports/service-contract): reports не держит "
                         "свой Caddy и TLS — изменение требования reports-service R31/R35")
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
