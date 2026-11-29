"""Владелец отчёта (author-workspace R19, R19a): строка `reports.package` занимается при первом создании отчёта —
черновиком автора или `sync` каталога — и меняется только под блокировкой этой строки (`SELECT … FOR UPDATE`) в
транзакции `draft`, `sync`, `publish` и уборки черновиков.
"""

from . import db


def lock_package(c, inst_id: str, report: str, create_owner: str | None = None) -> dict | None:
    """Строка отчёта под блокировкой; `create_owner` (`author` | `directory`) — занять id, если его нет."""
    if create_owner:
        db.run(c, "INSERT INTO reports.package (installation, report_id, version_id, published_at, owner) "
                  "VALUES (%s, %s, NULL, NULL, %s) ON CONFLICT (installation, report_id) DO NOTHING",
               inst_id, report, create_owner)
    return db.one(c, "SELECT * FROM reports.package WHERE installation = %s AND report_id = %s FOR UPDATE",
                  inst_id, report)


def storage_used(c, inst_id: str) -> int:
    """Сжатый объём слепков документов и черновиков инсталляции (R34)."""
    return int(db.one(c, "SELECT coalesce(sum(length(s.data)), 0) AS n FROM reports.snapshot s "
                         "JOIN reports.document d ON d.id = s.document_id WHERE d.installation = %s", inst_id)["n"])
