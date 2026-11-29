"""Точка входа `reports-service <команда>` (R37): `migrate`, `api --host --port`, `worker`, `healthcheck`."""

import argparse
import os
import sys
import time
import urllib.request

# Пульс исполнителя: файл, который `worker` обновляет раз в секунду; `healthcheck --worker` проверяет его свежесть
HEARTBEAT = os.environ.get("REPORTS_HEARTBEAT") or "/tmp/reports-worker.alive"
HEARTBEAT_STALE_S = 30


def healthcheck(worker: bool, port: int) -> int:
    """Проверка здоровья контейнера (HEALTHCHECK образа): API — `/health` 200; исполнитель — свежий пульс."""
    if worker:
        try:
            return 0 if time.time() - os.path.getmtime(HEARTBEAT) < HEARTBEAT_STALE_S else 1
        except OSError:
            return 1
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=4) as r:
            return 0 if r.status == 200 else 1
    except OSError:
        return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reports-service", description="Сервис отчётов Neral reports")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="применить миграции схемы reports (база — из PG*)")
    m.add_argument("--pending", action="store_true", help="только напечатать число неприменённых миграций")
    a = sub.add_parser("api", help="HTTP API")
    a.add_argument("--host", default="0.0.0.0")
    a.add_argument("--port", type=int, default=8080)
    sub.add_parser("worker", help="исполнители очереди прогонов и задач sync")
    h = sub.add_parser("healthcheck", help="проверка здоровья контейнера: API (по умолчанию) или исполнителя")
    h.add_argument("--worker", action="store_true")
    h.add_argument("--port", type=int, default=8080)
    w = sub.add_parser("author-wheel", help="колесо CLI автора и архив скилла (то, что раздаёт /author/)")
    w.add_argument("--out", default="dist", help="каталог результата")
    args = ap.parse_args(argv)
    if args.cmd == "migrate":
        from .migrate import main as migrate
        return migrate(args.pending)
    if args.cmd == "api":
        import signal

        import uvicorn
        # Конфиг инсталляций читается на каждом запросе: SIGHUP («перечитать конфиг», R7) не завершает процесс
        signal.signal(signal.SIGHUP, lambda *_: None)

        from .api import create_app
        # Журнал доступа выключен: в адресах страниц бывают одноразовые коды (R19). Адрес клиента за прокси —
        # из X-Forwarded-For от адресов FORWARDED_ALLOW_IPS (по умолчанию 127.0.0.1; в compose — Caddy)
        uvicorn.run(create_app(), host=args.host, port=args.port, access_log=False, log_level="warning",
                    proxy_headers=True, forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS") or "127.0.0.1")
        return 0
    if args.cmd == "worker":
        from .worker import main as worker
        return worker()
    if args.cmd == "healthcheck":
        return healthcheck(args.worker, args.port)
    if args.cmd == "author-wheel":
        from pathlib import Path

        from . import delivery
        for f in delivery.write(Path(args.out)):
            print(f"{f}  sha256 {delivery.sha256(f.read_bytes())}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
