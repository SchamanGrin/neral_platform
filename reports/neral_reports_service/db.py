"""База сервиса (схема `reports`): соединения из `PG*`, простой пул на процесс.

Код сервиса синхронный (psycopg 3); HTTP-обработчики зовут его в потоках (`anyio.to_thread`).
"""

import contextlib
import queue
import threading

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

__all__ = ["Jsonb", "Pool", "DbUnavailable", "pool"]


class DbUnavailable(Exception):
    pass


class Pool:
    def __init__(self, size: int = 8):
        self._free: queue.LifoQueue = queue.LifoQueue()
        self._sem = threading.BoundedSemaphore(size)

    def _new(self):
        try:
            # Параметры — из PG* окружения (libpq); пароль в журнал не попадает
            return psycopg.connect("", connect_timeout=5, row_factory=dict_row, autocommit=False)
        except psycopg.Error as e:
            raise DbUnavailable(f"база сервиса недоступна: {type(e).__name__}") from None

    @contextlib.contextmanager
    def conn(self):
        """Соединение в транзакции: выход без ошибки — commit, с ошибкой — rollback."""
        if not self._sem.acquire(timeout=30):
            raise DbUnavailable("нет свободного соединения с базой сервиса")
        c = None
        try:
            try:
                c = self._free.get_nowait()
                if c.closed or c.broken:
                    c = self._new()
            except queue.Empty:
                c = self._new()
            try:
                yield c
                c.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    c.rollback()
                raise
        except psycopg.OperationalError as e:
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()
                c = None
            raise DbUnavailable(f"база сервиса недоступна: {type(e).__name__}") from None
        finally:
            if c is not None and not c.closed:
                self._free.put(c)
            self._sem.release()


_pool: Pool | None = None
_lock = threading.Lock()


def pool() -> Pool:
    global _pool
    with _lock:
        if _pool is None:
            _pool = Pool()
        return _pool


def one(conn, sql: str, *args) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(sql, args or None)
        return cur.fetchone() if cur.description else None


def all_(conn, sql: str, *args) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, args or None)
        return cur.fetchall() if cur.description else []


def run(conn, sql: str, *args) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, args or None)
        return cur.rowcount
