"""Переходник `postgres` со слепком данных (спецификация 3.6, R18–R21).

Каждый вызов запроса — одна транзакция `READ ONLY` на одном соединении: `lock_timeout`, `statement_timeout`, область
в политику RLS (`set_config('reports.scope', …)`), проверка согласованности до и после запроса. Всё прочитанное
пишется в слепок в каноническом виде; `ReplaySource` читает только слепок.
"""

import datetime as dt
import gzip
import json

from . import canon
from .queries import to_server


class SourceError(Exception):
    code = "source_error"


class ConsistencyLost(Exception):
    code = "consistency_lost"


class SnapshotMiss(Exception):
    code = "snapshot_miss"


class _Recorder:
    def __init__(self):
        self.calls: list[dict] = []
        self._n: dict[str, int] = {}

    def key(self, name: str, params: dict) -> tuple[str, int]:
        k = canon.dumps([name, params])
        self._n[k] = self._n.get(k, 0) + 1
        return k, self._n[k]


class PostgresSource:
    def __init__(self, dsn: str, consistency: str, schemas: list, scope: dict, limits: dict, version_sql=None):
        self.dsn = dsn
        self.consistency = consistency
        self.schemas = list(schemas or [])
        self.scope = dict(scope or {})
        self.statement_timeout = int(limits.get("statement_timeout_ms") or 60000)
        self.max_rows = int(limits.get("max_rows") or 100000)
        self.max_bytes = int(limits.get("max_bytes") or 50_000_000)
        self.version_sql = version_sql
        self.rec = _Recorder()
        self.conn = None
        self.oids = None
        self.version = None
        self.taken_at = None

    def open(self) -> dict:
        import psycopg
        try:
            self.conn = psycopg.connect(self.dsn, connect_timeout=10, autocommit=False)
        except Exception as e:  # noqa: BLE001
            raise SourceError(f"источник недоступен: {type(e).__name__}: {_short(e)}") from None
        self.taken_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self._tx() as cur:
            if self.consistency == "strict":
                self.oids = self._read_oids(cur)
                if any(v is None for v in self.oids.values()):
                    missing = [k for k, v in self.oids.items() if v is None]
                    raise SourceError(f"рабочих схем нет в источнике: {', '.join(missing)}")
            if self.version_sql:
                self.version = self._read_version(cur)
        return {"version": self.version, "guarantee": self.consistency}

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _tx(self):
        conn = self.conn
        st = self.statement_timeout
        scope = canon.dumps(self.scope)

        class Tx:
            def __enter__(s):
                conn.read_only = True
                s.cur = conn.cursor()
                s.cur.execute("SET LOCAL lock_timeout = '2s'")
                s.cur.execute(f"SET LOCAL statement_timeout = {int(st)}")
                s.cur.execute("SET LOCAL TIME ZONE 'UTC'")
                s.cur.execute("SELECT set_config('reports.scope', %s, true)", (scope,))
                return s.cur

            def __exit__(s, et, ev, tb):
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                return False
        return Tx()

    def _read_oids(self, cur) -> dict:
        out = {}
        for s in self.schemas:
            cur.execute("SELECT oid FROM pg_namespace WHERE nspname = %s", (s,))
            row = cur.fetchone()
            out[s] = row[0] if row else None
        return out

    def _read_version(self, cur):
        cur.execute(self.version_sql)
        row = cur.fetchone()
        return None if row is None else str(canon.plain(canon.encode(row[0])))

    def query(self, name: str, text: str, params: dict, param_names: list) -> list[dict]:
        import psycopg
        bound = {p: params.get(p) for p in param_names}
        key, n = self.rec.key(name, {k: canon.encode(v) for k, v in bound.items()})
        try:
            with self._tx() as cur:
                self._check(cur, name)
                cur.execute(to_server(text, param_names), bound)
                if cur.description is None:
                    raise SourceError(f"запрос {name} не вернул строк (только SELECT)")
                cols = [d.name for d in cur.description]
                rows = cur.fetchmany(self.max_rows + 1)
                if len(rows) > self.max_rows:
                    raise SourceError(f"запрос {name}: больше {self.max_rows} строк — предел источника")
                self._check(cur, name)
        except (SourceError, ConsistencyLost):
            raise
        except psycopg.errors.LockNotAvailable:
            raise ConsistencyLost(f"запрос {name}: lock_timeout — подмена данных во время прогона") from None
        except psycopg.errors.DeadlockDetected:
            raise ConsistencyLost(f"запрос {name}: дедлок с обновлением данных") from None
        except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege,
                psycopg.errors.UndefinedFunction) as e:
            if self.consistency == "strict":
                raise ConsistencyLost(f"запрос {name}: объект исчез или нет прав после подмены: {_short(e)}") from None
            raise SourceError(f"запрос {name}: {_short(e)}") from None
        except psycopg.Error as e:
            raise SourceError(f"запрос {name}: {type(e).__name__}: {_short(e)}") from None
        enc = [{c: canon.encode(v) for c, v in zip(cols, r)} for r in rows]
        size = len(canon.dumps(enc))
        if size > self.max_bytes:
            raise SourceError(f"запрос {name}: ответ {size} байт — больше предела {self.max_bytes}")
        self.rec.calls.append({"name": name, "params": {k: canon.encode(v) for k, v in bound.items()}, "n": n,
                               "columns": cols, "rows": enc, "count": len(enc), "sha256": canon.sha256(enc)})
        return enc

    def _check(self, cur, name):
        if self.consistency == "strict":
            now = self._read_oids(cur)
            if now != self.oids:
                raise ConsistencyLost(f"запрос {name}: рабочие схемы источника подменены во время прогона")
        elif self.consistency == "version" and self.version_sql:
            v = self._read_version(cur)
            if v != self.version:
                raise ConsistencyLost(f"запрос {name}: метка версии данных сменилась ({self.version} → {v})")

    def snapshot(self, package_hash: str) -> dict:
        calls_hash = [c["sha256"] for c in self.rec.calls]
        sid = canon.sha256({"package": package_hash, "calls": [[c["name"], c["params"], c["n"], c["sha256"]]
                                                               for c in self.rec.calls]})
        return {"format_version": "1.0", "snapshot_id": sid, "package_hash": package_hash, "version": self.version,
                "guarantee": self.consistency, "taken_at": self.taken_at, "scope": self.scope,
                "calls": self.rec.calls, "calls_sha256": calls_hash}


class ReplaySource:
    """Строгое воспроизведение: только слепок, к источнику не обращается."""

    def __init__(self, snap: dict):
        self.snap = snap
        self.version = snap.get("version")
        self.consistency = snap.get("guarantee")
        self.taken_at = snap.get("taken_at")
        self.scope = snap.get("scope") or {}
        self.rec = _Recorder()
        self._index = {}
        for c in snap.get("calls", []):
            self._index[(canon.dumps([c["name"], c["params"]]), c["n"])] = c

    def open(self) -> dict:
        return {"version": self.version, "guarantee": self.consistency}

    def close(self):
        pass

    def query(self, name: str, text: str, params: dict, param_names: list) -> list[dict]:
        bound = {p: canon.encode(params.get(p)) for p in param_names}
        key, n = self.rec.key(name, bound)
        c = self._index.get((key, n))
        if c is None:
            raise SnapshotMiss(f"запроса {name} с параметрами {canon.dumps(bound)} (вызов {n}) нет в слепке")
        self.rec.calls.append(c)
        return c["rows"]

    def snapshot(self, package_hash: str) -> dict:
        return dict(self.snap)


def write_snapshot(path, snap: dict) -> None:
    data = canon.dumps(snap).encode("utf-8")
    with open(path, "wb") as f, gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
        gz.write(data)


def read_snapshot(path) -> dict:
    with gzip.open(path, "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def _short(e) -> str:
    return str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__
