"""ENTRYPOINT образа neral-lab/loader (B2): режимы по первому аргументу.

  (без аргументов)  загрузчик B1 (lab/gen/loader.py) по реквизитам lab_loader из окружения контейнера.
  sql               технический пример `lab.sh sql`: один SQL-запрос к HTTP-интерфейсу ClickHouse от
                    пользователя candidate (stdlib urllib, без новых зависимостей).

Пароли в argv не передаются: в обоих режимах они приходят только из окружения контейнера.

Окружение (задаёт `lab.sh reset-raw --yes` через --env-file с одной строкой):
  CLICKHOUSE_LOADER_PASSWORD — пароль пользователя ClickHouse lab_loader (обязательно)
  CLICKHOUSE_HOST, CLICKHOUSE_PORT, CLICKHOUSE_USER, CLICKHOUSE_DB — host/port/user/база загрузки
  LOADER_DATASET — каталог датасета (по умолчанию /dataset)
База загрузки в DSN подключения не выбирается: соединение открывается с текущей базой `default`, а
`load_dataset` создаёт базу загрузки сам (см. `load_dsn`).

Окружение (задаёт `lab.sh sql` через --env-file с одной строкой):
  CLICKHOUSE_CANDIDATE_PASSWORD — пароль пользователя ClickHouse candidate (обязательно)
  CLICKHOUSE_HOST, CLICKHOUSE_HTTP_PORT — host и порт HTTP-интерфейса (по умолчанию clickhouse:8123)
  SQL читается целиком из stdin.

Пароль экранируется для URL (quote), DSN существует только в памяти процесса. Любое исключение
печатается одной строкой без traceback: в сообщении исключения clickhouse-driver может быть DSN.
"""

import os
import sys
from pathlib import Path
import urllib.error
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, "/app/gen")
import loader  # noqa: E402  (код B1, принят в #8)


def _host_port(default_port: str, port_var: str) -> tuple[str, str]:
    return os.environ.get("CLICKHOUSE_HOST", "clickhouse"), os.environ.get(port_var, default_port)


def load_dsn(user: str, password: str, host: str, port: str) -> str:
    """DSN подключения загрузчика: текущая база — `default`, не база загрузки.

    clickhouse-driver выполняет `USE <database>` из DSN при подключении. С базой загрузки в DSN первая
    загрузка падала раньше, чем `loader.load_dataset` успевал её создать (`Code: 81 UNKNOWN_DATABASE:
    Database retail does not exist`, живой run6 на A2). База загрузки передаётся в load_dataset явно,
    все запросы B1 идут с полным именем `<db>.<table>`.
    """
    return f"clickhouse://{user}:{quote(password, safe='')}@{host}:{port}/default"


def run_load() -> int:
    password = os.environ.get("CLICKHOUSE_LOADER_PASSWORD")
    if not password:
        print("loader: в окружении нет CLICKHOUSE_LOADER_PASSWORD", file=sys.stderr)
        return 2
    host, port = _host_port("9000", "CLICKHOUSE_PORT")
    user = os.environ.get("CLICKHOUSE_USER", "lab_loader")
    db = os.environ.get("CLICKHOUSE_DB", "retail")
    dataset = Path(os.environ.get("LOADER_DATASET", "/dataset"))
    dsn = load_dsn(user, password, host, port)
    try:
        client = loader.connect(dsn)
        summary = loader.load_dataset(client, dataset, db)
    except Exception as e:  # noqa: BLE001 — сообщение без traceback: в нём может быть DSN
        msg = str(e).replace(password, "***").replace(dsn, "***")
        print(f"loader: загрузка не удалась: {type(e).__name__}: {msg}", file=sys.stderr)
        return 1
    m = summary["manifest"]
    print(f"загружено: база {db}, набор {m['case']}, seed {m['seed']}, "
          f"генератор {m['generator_version']}, строк {sum(summary['counts'].values())}")
    return 0


def http_sql(sql: bytes, password: str, host: str, port: str, timeout: float = 60.0) -> tuple[int, str]:
    """Один POST к HTTP-интерфейсу ClickHouse от пользователя candidate. Пароль — только в заголовках
    запроса (X-ClickHouse-User/Key), не в URL; ответ — (код HTTP, тело). Ошибка сети — исключение,
    сообщение обрабатывает вызывающий (в нём не должно быть пароля)."""
    url = f"http://{host}:{port}/?default_format=TSVRaw"
    req = Request(url, data=sql, method="POST", headers={
        "X-ClickHouse-User": "candidate",
        "X-ClickHouse-Key": password,
        "Content-Type": "text/plain",
    })
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def run_sql() -> int:
    password = os.environ.get("CLICKHOUSE_CANDIDATE_PASSWORD")
    if not password:
        print("sql: в окружении нет CLICKHOUSE_CANDIDATE_PASSWORD", file=sys.stderr)
        return 2
    host, port = _host_port("8123", "CLICKHOUSE_HTTP_PORT")
    sql = sys.stdin.buffer.read()
    try:
        status, body = http_sql(sql, password, host, port)
    except OSError as e:  # URLError — подкласс OSError; сообщение без пароля
        print(f"sql: запрос не выполнен: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    sys.stdout.write(body)
    if status != 200:
        print(f"sql: HTTP {status}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(run_sql() if mode == "sql" else run_load())
