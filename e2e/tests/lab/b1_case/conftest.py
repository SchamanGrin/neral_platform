"""Фикстуры приёмки B1 (clean_cloud, stand) — общие помощники стенда из tests/platform/e2e-stand-a2."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "platform" / "e2e-stand-a2"))

from st_kit import a2, clean_cloud, stand  # noqa: E402,F401  фикстуры
