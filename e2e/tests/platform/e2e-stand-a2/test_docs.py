"""T10 (A9): этап 5 ведётся командой стенда.

`ROOT_REPO` — корневой репозиторий (по умолчанию — каталог над `neral-e2e`). Удаление ручного стенда `~/e2e-run` на
демо-машине — ручная проверка после первого зелёного прогона (каталог приёмки), не этот тест.
"""

import os
from pathlib import Path

from st_kit import E2E_ROOT

CMD = "stand/a2/stand.sh"


def test_T10_process_uses_stand():
    root = Path(os.environ.get("ROOT_REPO", E2E_ROOT.parent))
    for doc in ("AGENTS.md", ".claude/skills/dev-test-fix/SKILL.md"):
        text = (root / doc).read_text(encoding="utf-8")
        assert CMD in text, f"{doc} не ведёт этап 5 через {CMD}"
