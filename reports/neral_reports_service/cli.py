"""Точка входа `reports-service <команда>` (R37): `migrate`, `api --host --port`, `worker`."""

import argparse
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reports-service", description="Сервис отчётов Neral reports")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="применить миграции схемы reports (база — из PG*)")
    a = sub.add_parser("api", help="HTTP API")
    a.add_argument("--host", default="0.0.0.0")
    a.add_argument("--port", type=int, default=8080)
    sub.add_parser("worker", help="исполнители очереди прогонов и задач sync")
    args = ap.parse_args(argv)
    if args.cmd == "migrate":
        from .migrate import main as migrate
        return migrate()
    if args.cmd == "api":
        import uvicorn

        from .api import create_app
        # Журнал доступа выключен: в адресах страниц бывают одноразовые коды (R19)
        uvicorn.run(create_app(), host=args.host, port=args.port, access_log=False, log_level="warning",
                    proxy_headers=True, forwarded_allow_ips="127.0.0.1")
        return 0
    if args.cmd == "worker":
        from .worker import main as worker
        return worker()
    return 2


if __name__ == "__main__":
    sys.exit(main())
