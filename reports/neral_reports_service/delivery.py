"""Поставка CLI автора (author-workspace R4): колесо `neral_reports-<версия>-py3-none-any.whl` и архив скилла.

Колесо автора — только пакет `neral_reports` (механизм и комплект знаний `neral_reports/kit/`), без кода сервиса,
миграций, `openapi.yaml`, конфигов и тестов; зависимости — `PyYAML` и `jsonschema`. Сборка детерминирована (время
файлов — фиксированное, порядок — по пути): одинаковые исходники — одинаковый SHA-256. Собирается своей целью
(`reports-service author-wheel --out <каталог>`, `make author-wheel`) и сервисом при первой раздаче (кэш процесса).
"""

import base64
import hashlib
import io
import tarfile
import zipfile
from functools import lru_cache
from pathlib import Path

import neral_reports

ENGINE = Path(neral_reports.__file__).resolve().parent
KIT = ENGINE / "kit"
DIST = "neral_reports"
REQUIRES = ("PyYAML>=6.0.1", "jsonschema>=4.10.3")
EPOCH = (2026, 1, 1, 0, 0, 0)


def version() -> str:
    return neral_reports.__version__


def wheel_name() -> str:
    return f"{DIST}-{version()}-py3-none-any.whl"


def _files() -> list[Path]:
    out = []
    for p in sorted(ENGINE.rglob("*")):
        rel = p.relative_to(ENGINE)
        if p.is_file() and "__pycache__" not in rel.parts and p.suffix not in (".pyc", ".pyo") \
                and not any(x.startswith(".") for x in rel.parts):
            out.append(p)
    return out


def _record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


@lru_cache(maxsize=1)
def wheel() -> bytes:
    info = f"{DIST}-{version()}.dist-info"
    meta = "\n".join(["Metadata-Version: 2.1", "Name: neral-reports", f"Version: {version()}",
                      "Summary: CLI автора AI-отчётов Neral reports: черновик, проверка, публикация",
                      "Requires-Python: >=3.10", *(f"Requires-Dist: {r}" for r in REQUIRES), ""]) + "\n"
    entries: list[tuple[str, bytes]] = [(f"neral_reports/{p.relative_to(ENGINE).as_posix()}", p.read_bytes())
                                        for p in _files()]
    entries += [(f"{info}/METADATA", meta.encode()),
                (f"{info}/WHEEL", b"Wheel-Version: 1.0\nGenerator: neral-reports-service\nRoot-Is-Purelib: true\n"
                                  b"Tag: py3-none-any\n"),
                (f"{info}/entry_points.txt", b"[console_scripts]\nreport = neral_reports.cli:main\n")]
    record = "".join(f"{n},{_record_hash(d)},{len(d)}\n" for n, d in entries) + f"{info}/RECORD,,\n"
    entries.append((f"{info}/RECORD", record.encode()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            zi = zipfile.ZipInfo(name, EPOCH)
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, data)
    return buf.getvalue()


@lru_cache(maxsize=1)
def skill_tar() -> bytes:
    """`create-ai-report/` — скилл комплекта (SKILL.md и справки) для своего каталога скиллов агента."""
    root = KIT / "skill"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as t:
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            ti = tarfile.TarInfo(rel)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = 0, 0, 0, "", ""
            if p.is_dir():
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                t.addfile(ti)
            else:
                data = p.read_bytes()
                ti.size, ti.mode = len(data), 0o644
                t.addfile(ti, io.BytesIO(data))
    # gzip с фиксированным временем: tarfile пишет mtime заголовка gzip из time() — перепаковываем
    import gzip
    raw = gzip.decompress(buf.getvalue())
    return gzip.compress(raw, mtime=0)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    w, s = out / wheel_name(), out / "skill.tar.gz"
    w.write_bytes(wheel())
    s.write_bytes(skill_tar())
    return [w, s]
