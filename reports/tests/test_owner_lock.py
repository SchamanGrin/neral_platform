"""Модульный тест блокировки владельца отчёта (author-workspace R19a, ревью W16): черновик автора и `sync` каталога
пересекаются на строке `reports.package` — второй ждёт первого и видит его владельца. Сквозной T42 пересечения не
гарантирует; здесь оно задано явно: первая транзакция держит строку, вторая проверяется на ожидании.

Нужна база сервиса: `REPORTS_TEST_DB=1` и `PG*` (схема применяется миграциями). Без них тест пропускается.
"""

import os
import secrets
import threading
import time
import unittest

HOLD_S = 0.7


@unittest.skipUnless(os.environ.get("REPORTS_TEST_DB") == "1", "нужна база сервиса: REPORTS_TEST_DB=1 и PG*")
class OwnerLock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neral_reports_service import migrate
        migrate.apply()

    def setUp(self):
        self.inst = "unit-w16-" + secrets.token_hex(4)

    def tearDown(self):
        from neral_reports_service import db
        with db.pool().conn() as c:
            db.run(c, "DELETE FROM reports.package WHERE installation = %s", self.inst)

    def _race(self, first: str, second: str) -> dict:
        """`first` занимает отчёт и держит строку HOLD_S; `second` пытается занять его же."""
        from neral_reports_service import db, owners
        holding, out = threading.Event(), {}

        def hold():
            with db.pool().conn() as c:
                out["first"] = owners.lock_package(c, self.inst, "rep", first)["owner"]
                holding.set()
                time.sleep(HOLD_S)

        def take():
            with db.pool().conn() as c:
                t0 = time.monotonic()
                out["second"] = owners.lock_package(c, self.inst, "rep", second)["owner"]
                out["waited"] = time.monotonic() - t0

        a = threading.Thread(target=hold)
        a.start()
        self.assertTrue(holding.wait(10), "первая транзакция не заняла строку")
        b = threading.Thread(target=take)
        b.start()
        b.join(HOLD_S / 2)
        out["blocked"] = b.is_alive()
        a.join(10)
        b.join(10)
        return out

    def test_author_first_sync_waits_and_sees_author(self):
        """Черновик автора занял отчёт → `sync` ждёт блокировку и видит владельца `author` (отказ report_owned_by_author)."""
        r = self._race("author", "directory")
        self.assertTrue(r["blocked"], "sync не ждал блокировку строки")
        self.assertEqual((r["first"], r["second"]), ("author", "author"))
        self.assertGreaterEqual(r["waited"], HOLD_S / 2)

    def test_sync_first_author_waits_and_sees_directory(self):
        """`sync` занял отчёт → черновик автора ждёт и видит владельца `directory` (409 report_owned_by_directory)."""
        r = self._race("directory", "author")
        self.assertTrue(r["blocked"], "черновик не ждал блокировку строки")
        self.assertEqual((r["first"], r["second"]), ("directory", "directory"))


if __name__ == "__main__":
    unittest.main()
