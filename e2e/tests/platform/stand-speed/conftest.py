"""Фикстуры приёмки stand-speed; помощники — `ss_kit.py`, общие со стендом — `../e2e-stand-a2/st_kit.py`
(каталоги с дефисом — не пакеты)."""

import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "e2e-stand-a2"))
sys.path.insert(0, str(HERE))

from st_kit import a2, clean_cloud, stand  # noqa: E402,F401  фикстуры
