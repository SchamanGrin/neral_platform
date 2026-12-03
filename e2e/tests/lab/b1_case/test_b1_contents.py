"""Набор task задачи `b1-live` на стенде: локальные тесты содержимого lab/gen (без docker/БД/облака).

Переиспользует unittest-набор `lab/gen/test_retail_small.py` целиком — pytest собирает его
`unittest.TestCase` (генератор, manifest, загрузчик, проверки, метрики). В набор task на ВМ
не входит облачная приёмка живого прогона (`test_b1_live.py`, маркер `cloud`) — её pytest
здесь не собирает: в этом файле нет ни одного теста. Путь к lab/gen задаёт conftest.py.
"""

from test_retail_small import *  # noqa: F401,F403
