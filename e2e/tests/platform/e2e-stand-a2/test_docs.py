"""T10 (A9): интеграционные и облачные проверки ведутся командой стенда, а не ручными действиями.

`ROOT_REPO` — корень платформы (по умолчанию — каталог над `e2e`). Удаление ручного стенда `~/e2e-run` на
демо-машине — ручная проверка после первого зелёного прогона, не этот тест.
"""

import os
from pathlib import Path

from st_kit import E2E_ROOT

CMD = "stand/a2/stand.sh"


def test_T10_process_uses_stand():
    root = Path(os.environ.get("ROOT_REPO", E2E_ROOT.parent))
    doc = ".agents/skills/dev-implement/SKILL.md"
    text = (root / doc).read_text(encoding="utf-8")
    assert CMD in text, f"{doc} не ведёт облачные проверки через {CMD}"
