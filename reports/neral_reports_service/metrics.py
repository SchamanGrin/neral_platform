"""`GET /metrics` (R13) — формат Prometheus, считается из базы на каждый опрос (прогоны не удаляются).

Наружу не публикуется: Caddy отдаёт только пути API и страниц (R31), `/metrics` — во внутренней сети.
"""

from . import config, db
from .owners import storage_used

BUCKETS = (5, 15, 30, 60, 120, 300, 600, 1800)
SNAP_BUCKETS = (10_000, 100_000, 1_000_000, 10_000_000, 100_000_000)       # размер слепка, байт (R33)


def render() -> str:
    with db.pool().conn() as c:
        by_status = db.all_(c, "SELECT status, count(*) AS n FROM reports.run GROUP BY status")
        dur = db.one(c, "SELECT " + ", ".join(
            f"count(*) FILTER (WHERE d <= {b}) AS le_{b}" for b in BUCKETS) + ", count(*) AS n, "
            "coalesce(sum(d), 0) AS s FROM (SELECT extract(epoch FROM finished_at - created_at) AS d "
            "FROM reports.run WHERE status = 'succeeded' AND finished_at IS NOT NULL) x")
        q = db.one(c, "SELECT count(*) AS n, coalesce(extract(epoch FROM now() - min(created_at)), 0) AS age "
                      "FROM reports.run WHERE status = 'queued'")
        cost = db.one(c, "SELECT coalesce(sum(cost), 0) AS s FROM reports.run")["s"]
        snap = db.one(c, "SELECT " + ", ".join(
            f"count(*) FILTER (WHERE snapshot_bytes <= {b}) AS le_{b}" for b in SNAP_BUCKETS) + ", count(*) AS n, "
            "coalesce(sum(snapshot_bytes), 0) AS s FROM reports.run WHERE snapshot_bytes IS NOT NULL")
        quota = []
        try:
            for inst in config.installations():
                lim = inst.limit("storage_quota_bytes")
                if lim:
                    quota.append((inst.id, min(storage_used(c, inst.id) / float(lim), 1.0)))
        except config.ConfigError:
            pass
    out = ["# HELP reports_runs_total Завершённые и текущие прогоны по статусу.", "# TYPE reports_runs_total counter"]
    counts = {r["status"]: r["n"] for r in by_status}
    for st in ("queued", "running", "succeeded", "failed", "cancelled"):
        out.append(f'reports_runs_total{{status="{st}"}} {counts.get(st, 0)}')
    out += ["# HELP reports_run_duration_seconds Длительность успешного прогона от постановки в очередь.",
            "# TYPE reports_run_duration_seconds histogram"]
    for b in BUCKETS:
        out.append(f'reports_run_duration_seconds_bucket{{le="{b}"}} {dur[f"le_{b}"]}')
    out += [f'reports_run_duration_seconds_bucket{{le="+Inf"}} {dur["n"]}',
            f"reports_run_duration_seconds_sum {float(dur['s']):.3f}",
            f"reports_run_duration_seconds_count {dur['n']}",
            "# HELP reports_queue_depth Прогоны в очереди.", "# TYPE reports_queue_depth gauge",
            f"reports_queue_depth {q['n']}",
            "# HELP reports_queue_oldest_seconds Возраст самого старого прогона в очереди.",
            "# TYPE reports_queue_oldest_seconds gauge", f"reports_queue_oldest_seconds {float(q['age']):.1f}",
            "# HELP reports_cost_usd_total Стоимость вызовов модели, USD.", "# TYPE reports_cost_usd_total counter",
            f"reports_cost_usd_total {float(cost):.6f}",
            "# HELP reports_snapshot_bytes Несжатый размер слепка прогона, байт (предел — limits.snapshot_max_bytes).",
            "# TYPE reports_snapshot_bytes histogram"]
    for b in SNAP_BUCKETS:
        out.append(f'reports_snapshot_bytes_bucket{{le="{b}"}} {snap[f"le_{b}"]}')
    out += [f'reports_snapshot_bytes_bucket{{le="+Inf"}} {snap["n"]}',
            f"reports_snapshot_bytes_sum {int(snap['s'])}", f"reports_snapshot_bytes_count {snap['n']}",
            "# HELP reports_storage_quota_ratio Заполнение квоты хранения инсталляции (0…1; оповещение — от 0.8).",
            "# TYPE reports_storage_quota_ratio gauge"]
    out += [f'reports_storage_quota_ratio{{installation="{i}"}} {r:.4f}' for i, r in quota]
    return "\n".join(out) + "\n"
