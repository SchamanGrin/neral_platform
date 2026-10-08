"""Артефакт версии пакета (R5): файлы каталога в базе и их распаковка в локальный кэш процесса.

Прогон и HTML версии документа исполняются из артефакта своей версии: правка или удаление каталога без `sync` их не
меняет. Кэш — `$TMPDIR/neral-reports-artifacts/<hash>`, распаковка атомарная (временный каталог → rename).
"""

import base64
import os
import shutil
import tempfile
from pathlib import Path

from neral_reports.package import _ignored

from . import db


def read_files(pkg_dir: Path) -> dict:
    """{относительный путь: base64} — те же файлы, что входят в хэш артефакта механизма."""
    out = {}
    for p in sorted(pkg_dir.rglob("*")):
        if p.is_file() and not _ignored(p, pkg_dir):
            out[str(p.relative_to(pkg_dir))] = base64.b64encode(p.read_bytes()).decode("ascii")
    return out


def cache_root() -> Path:
    return Path(os.environ.get("REPORTS_ARTIFACTS_DIR") or Path(tempfile.gettempdir()) / "neral-reports-artifacts")


def extract(version_id: int) -> Path:
    """Каталог пакета версии `version_id` из базы (кэш по хэшу)."""
    with db.pool().conn() as c:
        row = db.one(c, "SELECT hash FROM reports.package_version WHERE id = %s", version_id)
        if row is None:
            raise KeyError(f"версии пакета {version_id} нет")
        target = cache_root() / row["hash"]
        if target.is_dir():
            return target
        files = db.one(c, "SELECT files FROM reports.package_version WHERE id = %s", version_id)["files"]
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".x-", dir=root))
    try:
        for rel, b64 in files.items():
            p = (tmp / rel).resolve()
            if tmp.resolve() not in p.parents:
                raise ValueError(f"путь файла пакета вне каталога: {rel}")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(b64))
        try:
            os.rename(tmp, target)
        except OSError:                       # другой процесс успел распаковать ту же версию
            shutil.rmtree(tmp, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return target
