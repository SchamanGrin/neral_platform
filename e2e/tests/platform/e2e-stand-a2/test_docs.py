"""T10 (A9): этап 5 ведётся командой стенда; ручного стенда на демо-машине нет.

`ROOT_REPO` — корневой репозиторий (по умолчанию — каталог над `neral-e2e`); демо-машина — из `inventory.env`
`neral-devops` `servers/a2-demo/` (`ADMIN_USER`, `HOST_PUBLIC_IP`); проверка по ssh — только чтение.
"""

import os
from pathlib import Path

import pytest

from lib.a2api import read_env_file
from lib.sh import register_secret, run, step
from st_kit import E2E_ROOT

pytestmark = pytest.mark.server

CMD = "stand/a2/stand.sh"


def test_T10_process_uses_stand():
    root = Path(os.environ.get("ROOT_REPO", E2E_ROOT.parent))
    for doc in ("AGENTS.md", ".claude/skills/dev-test-fix/SKILL.md"):
        text = (root / doc).read_text(encoding="utf-8")
        assert CMD in text, f"{doc} не ведёт этап 5 через {CMD}"

    step("демо-машина: ручного стенда ~/e2e-run нет")
    devops = Path(os.environ.get("DEVOPS_REPO", E2E_ROOT.parent / "devops"))
    inv = read_env_file(devops / "servers" / "a2-demo" / "inventory.env")
    register_secret(inv["HOST_PUBLIC_IP"])                    # адрес машины — не в лог (принцип 3)
    r = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", f"{inv['ADMIN_USER']}@{inv['HOST_PUBLIC_IP']}",
             "test -e ~/e2e-run && echo есть || echo нет"], timeout=120)
    assert r.out.strip() == "нет", "на демо-машине остался ручной стенд ~/e2e-run"
