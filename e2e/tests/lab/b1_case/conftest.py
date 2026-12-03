"""Фикстуры и пути приёмки B1: clean_cloud, stand — tests/platform/e2e-stand-a2; тесты содержимого — lab/gen."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "platform" / "e2e-stand-a2"))

from st_kit import a2, clean_cloud, stand  # noqa: E402,F401  фикстуры

# тесты содержимого (test_b1_contents.py) импортируют unittest-набор lab/gen
for _root in Path(__file__).resolve().parents:
    if (_root / "lab" / "gen" / "schema.py").is_file():
        sys.path.insert(0, str(_root / "lab" / "gen"))
        break
else:
    raise FileNotFoundError("lab/gen не найден выше каталога тестов")
