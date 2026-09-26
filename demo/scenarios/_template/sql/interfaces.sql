-- Интерфейс metric_values (docs/platform-design.md, раздел 4) в {mart}; сырой слой не читает.
-- Упрощение скелета: чеки складываются по категориям (чек = одна категория). В реальной рознице чек бывает с
-- несколькими категориями — тогда чеки хранятся на грейне «месяц × магазин» отдельно, а под фильтром категории
-- «чеки» значат «чеки с этой категорией» (договорённость брифа).
-- Ставится на staging и повторно после подмены (тело plpgsql хранит имя схемы текстом).
--
-- metric_values(node, scope, period, month, filters) → узел × метрика:
--   value       значение за период: выручка ₽, чеки шт., средний чек ₽ = выручка / чеки;
--   yoy         Growth YoY, %: период к тому же периоду год назад;
--   short_term  к предыдущему периоду, % (выручка и чеки — по среднемесячным значениям);
--   trend_value T = YoY(M) − YoY(M−1), п.п., по последнему месяцу периода;
--   status      |yoy| ≤ порога — neutral, иначе positive/negative (higher_is_better); нет базы — no_data;
--   trend       |T| ≤ порога — flat, иначе up/down.
-- Периоды: month; quarter — с начала квартала по M; ytd; mat — 12 месяцев по M. Предыдущий период: M−1,
-- прошлый полный квартал, YTD(M−1), MAT(M−1).

CREATE OR REPLACE FUNCTION {mart}.period_months(p_period text, p_month date) RETURNS date[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT array_agg(m::date ORDER BY m) FROM generate_series(
        CASE p_period WHEN 'month' THEN p_month
                      WHEN 'quarter' THEN date_trunc('quarter', p_month)
                      WHEN 'ytd' THEN date_trunc('year', p_month)
                      WHEN 'mat' THEN p_month - interval '11 months' END,
        p_month, interval '1 month') m
$$;

CREATE OR REPLACE FUNCTION {mart}.prev_months(p_period text, p_month date) RETURNS date[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE p_period
        WHEN 'quarter' THEN {mart}.period_months('quarter', (date_trunc('quarter', p_month) - interval '1 month')::date)
        ELSE {mart}.period_months(p_period, (p_month - interval '1 month')::date) END
$$;

CREATE OR REPLACE FUNCTION {mart}.metric_values(
    p_node    text,
    p_scope   text,
    p_period  text,
    p_month   date,
    p_filters jsonb DEFAULT '{}')
RETURNS TABLE (
    node_id     text,
    node_name   text,
    node_type   text,
    level       smallint,
    level_name  text,
    metric      text,
    value       numeric,
    yoy         numeric,
    short_term  numeric,
    trend_value numeric,
    status      text,
    trend       text)
LANGUAGE plpgsql STABLE AS $fn$
#variable_conflict use_column
DECLARE
    v_bad text;
BEGIN
    SELECT string_agg(k, ', ') INTO v_bad FROM jsonb_object_keys(coalesce(p_filters, '{}')) k
    WHERE k NOT IN ('category');
    IF v_bad IS NOT NULL THEN
        RAISE EXCEPTION 'metric_values: неизвестные фильтры: %', v_bad USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN QUERY
    WITH targets AS (
        SELECT h.node_id, h.node_name, h.level, h.level_name FROM {mart}.hierarchy h
        WHERE (p_scope = 'self' AND h.node_id = p_node) OR (p_scope = 'children' AND h.parent_id = p_node)),
    win AS (   -- окна: cur/ly — период и год назад; prev — предыдущий период; m0/m1 (+ly) — месяцы M и M−1 для T
        SELECT 'cur' AS k, m FROM unnest({mart}.period_months(p_period, p_month)) m
        UNION ALL SELECT 'ly', (m - interval '1 year')::date FROM unnest({mart}.period_months(p_period, p_month)) m
        UNION ALL SELECT 'prev', m FROM unnest({mart}.prev_months(p_period, p_month)) m
        UNION ALL SELECT 'm0', p_month
        UNION ALL SELECT 'm0ly', (p_month - interval '1 year')::date
        UNION ALL SELECT 'm1', (p_month - interval '1 month')::date
        UNION ALL SELECT 'm1ly', (p_month - interval '13 months')::date),
    nmonths AS (SELECT k, count(*)::numeric AS n FROM win GROUP BY k),
    agg AS (
        SELECT t.node_id, w.k, sum(f.revenue) AS rev, sum(f.checks)::numeric AS chk, count(DISTINCT f.month_start) AS nm
        FROM targets t
        JOIN {mart}.node_store ns ON ns.node_id = t.node_id
        JOIN {mart}.fact_sales f ON f.store_id = ns.store_id
        JOIN win w ON w.m = f.month_start
        WHERE p_filters ->> 'category' IS NULL OR f.category_id::text = p_filters ->> 'category'
        GROUP BY t.node_id, w.k),
    -- значение метрики по окну; для выручки и чеков in_avg — среднемесячное (сравнение периодов разной длины)
    vals AS (
        SELECT a.node_id, a.k, mt.metric,
               CASE WHEN a.nm < nm.n THEN NULL                      -- окно выходит за данные — нет наблюдения
                    WHEN mt.metric = 'revenue' THEN a.rev
                    WHEN mt.metric = 'checks' THEN a.chk
                    ELSE a.rev / nullif(a.chk, 0) END AS v,
               CASE WHEN mt.metric = 'avg_check' THEN 1 ELSE nm.n END AS per
        FROM agg a JOIN nmonths nm ON nm.k = a.k
        CROSS JOIN (VALUES ('revenue'), ('checks'), ('avg_check')) mt(metric)),
    piv AS (
        SELECT t.node_id, t.node_name, t.level, t.level_name, mt.metric,
               max(v.v) FILTER (WHERE v.k = 'cur') AS cur, max(v.v) FILTER (WHERE v.k = 'ly') AS ly,
               max(v.v / v.per) FILTER (WHERE v.k = 'cur') AS cur_avg, max(v.v / v.per) FILTER (WHERE v.k = 'prev') AS prev_avg,
               max(v.v) FILTER (WHERE v.k = 'm0') AS m0, max(v.v) FILTER (WHERE v.k = 'm0ly') AS m0ly,
               max(v.v) FILTER (WHERE v.k = 'm1') AS m1, max(v.v) FILTER (WHERE v.k = 'm1ly') AS m1ly
        FROM targets t
        CROSS JOIN (VALUES ('revenue'), ('checks'), ('avg_check')) mt(metric)
        LEFT JOIN vals v ON v.node_id = t.node_id AND v.metric = mt.metric
        GROUP BY t.node_id, t.node_name, t.level, t.level_name, mt.metric),
    calc AS (
        SELECT p.*, round((p.cur / nullif(p.ly, 0) - 1) * 100, 4) AS g,
               round((p.cur_avg / nullif(p.prev_avg, 0) - 1) * 100, 4) AS st,
               round(((p.m0 / nullif(p.m0ly, 0)) - (p.m1 / nullif(p.m1ly, 0))) * 100, 4) AS t
        FROM piv p)
    SELECT c.node_id, c.node_name, 'geo'::text, c.level, c.level_name, c.metric, round(c.cur, 2), c.g, c.st, c.t,
           CASE WHEN c.g IS NULL THEN 'no_data'
                WHEN abs(c.g) <= m.status_threshold THEN 'neutral'
                WHEN (c.g > 0) = m.higher_is_better THEN 'positive' ELSE 'negative' END,
           CASE WHEN c.t IS NULL THEN 'no_data'
                WHEN abs(c.t) <= m.trend_threshold THEN 'flat'
                WHEN (c.t > 0) = m.higher_is_better THEN 'up' ELSE 'down' END
    FROM calc c JOIN {mart}.cfg_metric m ON m.metric = c.metric
    ORDER BY c.node_id, c.metric;
END
$fn$;

-- summary — образец функции API сценария (scenario.yaml → api): страница сценария (web/index.tsx) вызывает её
-- ручкой /api/<slug>/fn/summary. Сигнатура для API — одна: (p jsonb) RETURNS jsonb (или json).
-- Неверный параметр — invalid_parameter_value: web отвечает 422 с этим текстом. Без month — последний месяц данных.
CREATE OR REPLACE FUNCTION {mart}.summary(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_period text := coalesce(p ->> 'period', 'month');
    v_month  date;
BEGIN
    IF p ? 'month' AND coalesce(p ->> 'month', '') !~ '^\d{4}-\d{2}-01$' THEN
        RAISE EXCEPTION 'summary: month — первое число месяца, YYYY-MM-01' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_month := coalesce((p ->> 'month')::date, (SELECT max(month_start) FROM {mart}.fact_sales));
    RETURN jsonb_build_object('period', v_period, 'month', v_month, 'metrics', (
        SELECT jsonb_object_agg(m.metric, jsonb_build_object('value', m.value, 'yoy', m.yoy, 'status', m.status))
        FROM {mart}.metric_values('co', 'self', v_period, v_month) m));
END
$fn$;
