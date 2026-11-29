"""T1 (A1): инфраструктура тестового проекта создаётся один раз и повторный запуск её не множит."""

import pytest

from lib.sh import run, step

pytestmark = pytest.mark.cloud


def test_T1_infra_idempotent(stand, a2, clean_cloud):
    for i in (1, 2):
        step("infra, запуск %d", i)
        run(["bash", stand, "infra"], timeout=900, stream=True)

    nets = [n for n in a2.networks() if n.get("name") == "e2e-net"]
    assert len(nets) == 1, f"сетей e2e-net в проекте: {len(nets)}, ожидалась одна"

    groups = [g for g in a2.security_groups() if g.get("name") == "e2e-ssh"]
    assert len(groups) == 1, f"групп e2e-ssh в проекте: {len(groups)}, ожидалась одна"

    ingress = [r for r in a2.security_group(groups[0]["id"]).get("rules", []) if r.get("direction") == "ingress"]
    allowed = {(r.get("protocol"), str(r.get("port_range_min")), str(r.get("port_range_max"))) for r in ingress}
    assert allowed == {("tcp", "22", "22")}, f"входящие правила e2e-ssh: {sorted(allowed)}, ожидалось только tcp 22"
