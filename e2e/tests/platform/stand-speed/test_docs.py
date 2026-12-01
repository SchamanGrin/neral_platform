"""T12 (A14, R16): круги отладки ведутся сессией (`up`/`test`/`down`), полный прогон — `run`; паспорт — тариф и сессии.

`ROOT_REPO` — корень платформы (по умолчанию — каталог над `e2e`); `DEVOPS_REPO` — каталог `devops`.
"""

import os
from pathlib import Path

from st_kit import E2E_ROOT, e2e_repo


def _text(p: Path) -> str:
    assert p.exists(), f"нет {p}"
    return p.read_text(encoding="utf-8")


def test_T12_process_uses_session():
    root = Path(os.environ.get("ROOT_REPO", E2E_ROOT.parent))
    devops = Path(os.environ.get("DEVOPS_REPO", E2E_ROOT.parent / "devops"))
    docs = {
        "dev-implement": _text(root / ".agents/skills/dev-implement/SKILL.md"),
        "README стенда": _text(e2e_repo() / "stand/a2/README.md"),
    }
    for name, text in docs.items():
        for cmd in ("stand.sh up", "stand.sh test", "stand.sh down", "stand.sh run"):
            assert cmd in text, f"{name}: нет `{cmd}`"
    assert "--workers" in docs["README стенда"], "README стенда не описывает --workers"
    passport = _text(devops / "servers/a2-test/README.md")
    assert "m1.medium" in passport, "паспорт servers/a2-test: нет тарифа m1.medium"
    assert "сесси" in passport, "паспорт servers/a2-test: нет описания сессий отладки"
