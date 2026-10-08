"""М4: локальный стенд в Docker — `make up`, здоровье, наружу только Caddy, сохранность данных (A26, A27).

Нужен образ `neral-reports/service:$REPORTS_TAG` (собирает владелец) и скачанные сторонние образы compose.
"""

import os
import re
import time
from pathlib import Path

import pytest

from lib import llm_stub as ls
from rs_kit import SCOPE_T1, default_scenario, document_id
from rs_stand import Stand, bridge_ip, sh

pytestmark = [pytest.mark.local, pytest.mark.destructive]

MAKE_TARGETS = ["help", "up", "down", "logs", "test", "check", "migrate", "build", "deploy", "publish"]


@pytest.fixture
def stand(service_factory, pg, source_db, tmp_path):
    repo = Path(os.environ["REPORTS_REPO"]).resolve()
    stub = ls.LLMStub(default_scenario, host=bridge_ip()).start()
    cfg = service_factory()
    cfg.write_installation()
    cfg.add_package()
    # роль только на чтение, как в М1–М3: суперпользователя сервис отвергает (R5, source_unsafe); адрес — внутри сети стенда
    dsn = cfg.source_dsn.replace(f"@127.0.0.1:{pg.port}/", f"@{pg.name}:5432/")
    assert pg.name in dsn, dsn
    port = stub.base_url.rsplit(":", 1)[1]
    s = Stand(repo, tmp_path, cfg, f"http://host.docker.internal:{port}", {"SRC_MAIN_DSN": dsn})
    s.server_key = cfg.server_key
    s.stub = stub
    try:
        s.make("up", timeout=1200)
        s.wait_healthy()
        sh(["docker", "network", "connect", s.network(), pg.name])       # источник — по адресу из DSN (R32)
        yield s
    finally:
        if s.containers():
            sh(["docker", "network", "disconnect", "-f", s.network(), pg.name], check=False)
        s.clean()
        stub.stop()


def test_T49_make_targets():
    repo = Path(os.environ["REPORTS_REPO"])
    out = sh(["make", "help"], cwd=repo).stdout
    missing = [t for t in MAKE_TARGETS if not re.search(rf"(^|\s){t}(\s|$|\b)", out)]
    assert not missing, f"в make help нет целей: {missing}"


def test_T50_stand_healthy_only_caddy_outside(stand):
    cs = stand.containers()
    for svc in ("caddy", "reports", "worker", "migrate", "postgres"):
        assert svc in cs, f"нет сервиса {svc}: {sorted(cs)}"
    assert cs["migrate"]["State"]["ExitCode"] == 0
    for name, c in cs.items():
        bindings = {p: b for p, b in (c["NetworkSettings"]["Ports"] or {}).items() if b}
        if name == "caddy":
            assert set(bindings) <= {"443/tcp", "80/tcp"}, bindings
        else:
            assert not bindings, f"{name} опубликован наружу: {bindings}"
        if name != "migrate":
            assert c["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped", name
            assert c["State"].get("Health"), f"у {name} нет healthcheck"
    assert cs["reports"]["Config"]["User"] not in ("", "0", "root"), "сервис работает от root"
    probe = "ls /ms-playwright 2>/dev/null; command -v chrome-headless-shell chromium 2>/dev/null; echo"
    found = stand.compose("exec", "-T", "worker", "sh", "-c", probe + "; env | grep -i chrome || true").stdout
    assert "chrome" in found.lower(), "в образе исполнителя нет браузера для проверки правки (О1, R30)"
    with stand.client() as c:
        h = c.get("/health")
        assert h.status_code == 200 and h.json()["version"] == stand.tag, h.text
        assert c.get("/metrics").status_code == 404, "/metrics виден снаружи"
        assert c.get("/widget/neral-report.js").status_code == 200


def test_T51_recreate_keeps_documents(stand):
    with stand.client(Authorization=f"Bearer {stand.server_key}") as c:
        assert c.post("/v1/admin/packages:sync").status_code == 200
        r = c.post("/v1/runs", json={"report": "sales_change", "params": {"current": "2026-02", "previous": "2026-01"},
                                        "scope": SCOPE_T1})          # область ключа — в теле (R18, спека 0.7)
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
        end = time.monotonic() + 180
        st = {}
        while time.monotonic() < end:
            st = c.get(f"/v1/runs/{run_id}").json()
            if st["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(1)
        assert st.get("status") == "succeeded", st
        did = document_id(st)
    stand.compose("up", "-d", "--force-recreate", "--wait")
    stand.wait_healthy()
    with stand.client(Authorization=f"Bearer {stand.server_key}") as c:
        assert c.get(f"/v1/documents/{did}").status_code == 200, "документ потерян при пересоздании контейнеров"
