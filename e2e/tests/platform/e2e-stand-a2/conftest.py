"""Фикстуры приёмки e2e-stand-a2; помощники — `st_kit.py` (каталог с дефисом — не пакет)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from st_kit import a2, clean_cloud, stand  # noqa: E402,F401  фикстуры
