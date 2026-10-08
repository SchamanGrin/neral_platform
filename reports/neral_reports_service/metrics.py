"""`GET /metrics` (R13) — формат Prometheus, считается из базы на каждый опрос (прогоны не удаляются).

Наружу не публикуется: Caddy отдаёт только пути API и страниц (R31), `/metrics` — во внутренней сети.
"""

from . import db

BUCKETS = (5, 15, 30, 60, 120, 300, 600, 1800)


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
            f"reports_cost_usd_total {float(cost):.6f}"]
    return "\n".join(out) + "\n"
