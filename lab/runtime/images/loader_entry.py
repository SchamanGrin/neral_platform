"""ENTRYPOINT образа neral-lab/loader (B2): запускает загрузчик B1 (lab/gen/loader.py) по реквизитам
из окружения контейнера — пароль в argv не передаётся.

Окружение (задаёт `lab.sh reset-raw --yes` через --env-file с одной строкой):
  CLICKHOUSE_LOADER_PASSWORD — пароль пользователя ClickHouse lab_loader (обязательно)
  CLICKHOUSE_HOST, CLICKHOUSE_PORT, CLICKHOUSE_USER, CLICKHOUSE_DB — host/port/user/база загрузки
  LOADER_DATASET — каталог датасета (по умолчанию /dataset)
Пароль экранируется для URL (quote), DSN существует только в памяти процесса. Любое исключение
печатается одной строкой без traceback: в сообщении исключения clickhouse-driver может быть DSN.
"""

import os
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, "/app/gen")
import loader  # noqa: E402  (код B1, принят в #8)


def main() -> int:
    password = os.environ.get("CLICKHOUSE_LOADER_PASSWORD")
    if not password:
        print("loader: в окружении нет CLICKHOUSE_LOADER_PASSWORD", file=sys.stderr)
        return 2
    host = os.environ.get("CLICKHOUSE_HOST", "clickhouse")
    port = os.environ.get("CLICKHOUSE_PORT", "9000")
    user = os.environ.get("CLICKHOUSE_USER", "lab_loader")
    db = os.environ.get("CLICKHOUSE_DB", "retail")
    dataset = Path(os.environ.get("LOADER_DATASET", "/dataset"))
    dsn = f"clickhouse://{user}:{quote(password, safe='')}@{host}:{port}/{db}"
    try:
        client = loader.connect(dsn)
        summary = loader.load_dataset(client, dataset, db)
    except Exception as e:  # noqa: BLE001 — сообщение без traceback: в нём может быть DSN с паролем
        msg = str(e).replace(password, "***").replace(dsn, "***")
        print(f"loader: загрузка не удалась: {type(e).__name__}: {msg}", file=sys.stderr)
        return 1
    m = summary["manifest"]
    print(f"загружено: база {db}, seed {m['seed']}, генератор {m['generator_version']}, "
          f"строк {sum(summary['counts'].values())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
