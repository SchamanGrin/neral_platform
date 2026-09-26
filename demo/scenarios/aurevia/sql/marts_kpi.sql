-- Функция KPI дашборда. Создаётся в рабочей схеме витрин {schema} после подмены; {src} — схема датасета
-- (нужна только для уровня точек: там агрегация идёт по сырым фактам точек одной территории / города).
--
-- {schema}.kpi(node, scope, period, month, фильтры) → строка на узел × метрику:
--   value       текущее значение: ₽, шт., % (market_share, wd), шт./SKU-точку/мес. (velocity);
--   yoy         Growth YoY, % (sell_out, volume, velocity) или Δ YoY, п.п. (market_share, wd) → status;
--   short_term  к предыдущему периоду: Growth, % или Δ, п.п. (для ₽ и шт. — по среднемесячным значениям);
--   trend_value T = YoY(M) − YoY(M−1), п.п., по последнему месяцу периода (контракт метрик) → trend.
-- scope = 'self' — сам узел (headline KPI), 'children' — дочерние узлы; дети листа — точки (outlet).
-- Ответственный точки — менеджер её территории продаж.
-- p_groups (только children листа) — группы точек вместо самих точек (кластеры карты всех масштабов):
--   {"<точка или группа>": "<родительская группа>", …}. Группа = все точки её поддерева; метрики — те же
--   формулы по суммам точек группы; ответственный — ближайший общий руководитель территорий её точек (cd).
-- Периоды: month; quarter — с начала квартала по месяц M; ytd; mat — 12 месяцев по M.
-- Предыдущий период — та же конструкция на шаг назад: M−1, прошлый полный квартал, YTD(M−1), MAT(M−1).
-- Нет наблюдения (окно вне данных, пустой знаменатель) → NULL и status/trend = 'no_data', не 0.
--
-- Запрос собирается динамически с литералами (список месяцев и точек): так планировщик берёт индексы
-- по первичному ключу сырых фактов. jit = off: оценка стоимости завышена, JIT-компиляция (~0,8 с)
-- дольше самого запроса. work_mem = 256MB: на уровне точек агрегируется до ~3 млн строк, с 4MB по
-- умолчанию сортировки уходят на диск (×10 по времени).

DROP FUNCTION IF EXISTS {schema}.kpi(text, text, text, date, text, text, text, text, smallint, smallint);
CREATE OR REPLACE FUNCTION {schema}.kpi(
    p_node            text,
    p_scope           text,
    p_period          text,
    p_month           date,
    p_brand           text DEFAULT NULL,
    p_category        text DEFAULT NULL,
    p_subcategory_key text DEFAULT NULL,
    p_sku             text DEFAULT NULL,
    p_channel         smallint DEFAULT NULL,
    p_retailer        smallint DEFAULT NULL,
    p_groups          jsonb DEFAULT NULL)
RETURNS TABLE (
    node_id          text,
    node_name        text,
    node_type        text,
    level            smallint,
    level_name       text,
    manager_name     text,
    manager_position text,
    city_id          smallint,
    latitude         numeric,
    longitude        numeric,
    metric           text,
    value            numeric,
    yoy              numeric,
    short_term       numeric,
    trend_value      numeric,
    status           text,
    trend            text)
LANGUAGE plpgsql STABLE SET jit = off SET work_mem = '256MB' AS $fn$
DECLARE
    v_brand   text;
    v_lvl     text;
    v_pkey    text;
    v_dmin    date;
    v_dmax    date;
    v_cs      date;
    v_ps      date;
    v_pe      date;
    v_wins    text;
    v_months  date[];
    v_cats    text[];
    v_leaf    boolean;
    v_terrs   integer[];
    v_filtered boolean;  -- на уровне точек есть фильтр канала / сети
    v_outlets integer[];
    v_nodes   text;
    v_base    text;
    v_skus    text[];  -- SKU среза: списком, а не join со справочником — иначе планировщик ошибается в оценке
    v_chan    text;  -- фильтр канала / сети по алиасу f (витрины)
    v_cl      text := '';  -- CTE замыкания «точка → все её группы» (p_groups)
    v_win     text;  -- суммы по окнам на узел; для групп — сумма сумм точек
BEGIN
    IF p_scope NOT IN ('self', 'children') OR p_period NOT IN ('month', 'quarter', 'ytd', 'mat') THEN
        RAISE EXCEPTION 'kpi: scope % / period % не поддерживается', p_scope, p_period;
    END IF;
    SELECT g.is_leaf INTO v_leaf FROM {schema}.geo_node g WHERE g.node_id = p_node;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'kpi: нет узла %', p_node;
    END IF;
    IF p_groups IS NOT NULL AND NOT (p_scope = 'children' AND v_leaf) THEN
        RAISE EXCEPTION 'kpi: группы точек — только для children листа (узел %)', p_node;
    END IF;

    v_brand := coalesce(p_brand, (SELECT m.value #>> '{}' FROM {schema}.meta m WHERE m.key = 'default_brand'));
    v_lvl := CASE WHEN p_sku IS NOT NULL THEN 'sku' WHEN p_subcategory_key IS NOT NULL THEN 'subcategory' ELSE 'category' END;
    v_pkey := coalesce(p_sku, p_subcategory_key, p_category);
    SELECT (m.value ->> 'min_month')::date, (m.value ->> 'max_month')::date INTO v_dmin, v_dmax
    FROM {schema}.meta m WHERE m.key = 'period';

    v_cs := CASE p_period WHEN 'month' THEN p_month
                          WHEN 'quarter' THEN date_trunc('quarter', p_month)::date
                          WHEN 'ytd' THEN date_trunc('year', p_month)::date
                          ELSE (p_month - interval '11 months')::date END;
    v_ps := CASE p_period WHEN 'month' THEN (p_month - interval '1 month')::date
                          WHEN 'quarter' THEN (date_trunc('quarter', p_month) - interval '3 months')::date
                          WHEN 'ytd' THEN date_trunc('year', p_month - interval '1 month')::date
                          ELSE (p_month - interval '12 months')::date END;
    v_pe := CASE p_period WHEN 'quarter' THEN (date_trunc('quarter', p_month) - interval '1 month')::date
                          ELSE (p_month - interval '1 month')::date END;

    -- окна: c — текущий период, l — он же год назад, p — предыдущий период, m0/m1/m12/m13 — месяцы тренда.
    -- Окно вне диапазона данных не участвует → соответствующие значения NULL.
    WITH w(win, ws, we) AS (VALUES
        ('c',   v_cs, p_month),
        ('l',   (v_cs - interval '12 months')::date, (p_month - interval '12 months')::date),
        ('p',   v_ps, v_pe),
        ('m0',  p_month, p_month),
        ('m1',  (p_month - interval '1 month')::date, (p_month - interval '1 month')::date),
        ('m12', (p_month - interval '12 months')::date, (p_month - interval '12 months')::date),
        ('m13', (p_month - interval '13 months')::date, (p_month - interval '13 months')::date)),
    ok AS (SELECT * FROM w WHERE w.ws >= v_dmin AND w.we <= v_dmax)
    SELECT (SELECT string_agg(format('(%L, %L::date, %L::date, %s)', ok.win, ok.ws, ok.we,
                                     extract(year FROM age(ok.we, ok.ws)) * 12 + extract(month FROM age(ok.we, ok.ws)) + 1), ', ')
            FROM ok),
           (SELECT array_agg(DISTINCT gs::date) FROM ok, generate_series(ok.ws, ok.we, interval '1 month') gs)
    INTO v_wins, v_months;
    v_months := coalesce(v_months, '{}');
    v_wins := coalesce(v_wins, $$(NULL, NULL::date, NULL::date, 1)$$);

    SELECT array_agg(DISTINCT d.category), array_agg(d.sku_id) INTO v_cats, v_skus FROM {schema}.dim_product d
    WHERE d.brand = v_brand
      AND (p_category IS NULL OR d.category = p_category)
      AND (p_subcategory_key IS NULL OR d.subcategory_key = p_subcategory_key)
      AND (p_sku IS NULL OR d.sku_id = p_sku);
    v_cats := coalesce(v_cats, '{}');
    v_skus := coalesce(v_skus, '{}');
    v_chan := CASE WHEN p_channel IS NULL THEN '' ELSE format(' AND f.channel_id = %s', p_channel) END
        || CASE WHEN p_retailer IS NULL THEN '' ELSE format(' AND f.retailer_id = %s', p_retailer) END;

    IF p_scope = 'children' AND v_leaf THEN
        SELECT array_agg(t.territory_id) INTO v_terrs FROM {schema}.geo_node_territory t WHERE t.node_id = p_node;
        SELECT array_agg(o.outlet_id ORDER BY o.outlet_id) INTO v_outlets
        FROM {schema}.dim_outlet o
        WHERE o.territory_id = ANY (v_terrs)
          AND (p_channel IS NULL OR o.channel_id = p_channel)
          AND (p_retailer IS NULL OR o.retailer_id = p_retailer);
        v_outlets := coalesce(v_outlets, '{}');
        v_filtered := p_channel IS NOT NULL OR p_retailer IS NOT NULL;
        v_nodes := format($q$
            SELECT o.outlet_id::text AS node_id, o.outlet_name AS node_name, 'outlet'::text AS node_type,
                   (g.level + 1)::smallint AS level, 'Точка'::text AS level_name, t.manager_name,
                   t.manager_position, o.city_id, o.latitude::numeric AS latitude,
                   o.longitude::numeric AS longitude
            FROM {schema}.dim_outlet o JOIN {schema}.geo_node g ON g.node_id = %L
            JOIN {schema}.geo_node t ON t.node_id = 'cd:' || o.territory_id
            WHERE o.outlet_id = ANY (%L::integer[])$q$, p_node, v_outlets);
        IF p_groups IS NOT NULL THEN
            -- $1 — p_groups (EXECUTE … USING): рёбра «потомок → группа», замыкание от точек вверх
            v_cl := format($q$RECURSIVE e AS (SELECT j.key AS child, j.value AS parent FROM jsonb_each_text($1) j),
            cl AS (SELECT o.outlet_id, e.parent AS grp
                   FROM e JOIN {schema}.dim_outlet o ON o.outlet_id::text = e.child
                   WHERE o.outlet_id = ANY (%L::integer[])
                   UNION ALL
                   SELECT cl.outlet_id, e.parent FROM cl JOIN e ON e.child = cl.grp),$q$, v_outlets);
            -- общий руководитель — самый глубокий узел cd, в который входят все территории точек группы
            v_nodes := format($q$
            SELECT g.grp AS node_id, NULL::text AS node_name, 'cluster'::text AS node_type,
                   (n.level + 1)::smallint AS level, 'Кластер'::text AS level_name, m.manager_name,
                   m.manager_position, NULL::smallint AS city_id, NULL::numeric AS latitude, NULL::numeric AS longitude
            FROM (SELECT cl.grp, array_agg(DISTINCT o.territory_id) AS terrs
                  FROM cl JOIN {schema}.dim_outlet o USING (outlet_id) GROUP BY 1) g
            JOIN {schema}.geo_node n ON n.node_id = %L
            LEFT JOIN LATERAL (
                SELECT a.manager_name, a.manager_position
                FROM {schema}.geo_node_territory gt JOIN {schema}.geo_node a USING (node_id)
                WHERE a.view = 'cd' AND gt.territory_id = ANY (g.terrs)
                GROUP BY a.node_id, a.level, a.manager_name, a.manager_position
                HAVING count(*) = cardinality(g.terrs)
                ORDER BY a.level DESC LIMIT 1) m ON true$q$, p_node);
        END IF;
        IF p_subcategory_key IS NULL AND p_sku IS NULL
           AND v_brand = (SELECT m.value #>> '{}' FROM {schema}.meta m WHERE m.key = 'default_brand') THEN
        -- бренд / категория: витрина точек, строки территории лежат подряд
        v_base := format($q$
            SELECT f.outlet_id::text AS node_id, f.month_start, sum(f.sales_rub) AS s, sum(f.units)::numeric AS u,
                   sum(f.pairs)::numeric AS pr, sum(f.market_rub) AS mk, sum(f.wd_num_rub) AS wd
            FROM {schema}.fact_outlet f
            WHERE f.territory_id = ANY (%1$L::integer[]) AND f.month_start = ANY (%2$L::date[])
              AND f.category_id IN (SELECT c.category_id FROM {schema}.dim_category c WHERE c.category = ANY (%3$L::text[]))
              %4$s
            GROUP BY f.outlet_id, f.month_start$q$, v_terrs, v_months, v_cats,
            CASE WHEN v_filtered THEN format('AND f.outlet_id = ANY (%L::integer[])', v_outlets) ELSE '' END);
        ELSE
        -- подкатегория / SKU: сырые факты по первичному ключу (month_start, outlet_id, …)
        v_base := format($q$
            WITH b AS (
                SELECT f.outlet_id, f.month_start, d.category,
                       sum(f.brand_sales_rub) AS s, sum(f.brand_units) AS u, count(*) AS pr
                FROM {src}.fact_brand_sales_monthly f JOIN {schema}.dim_product d USING (sku_id)
                WHERE f.month_start = ANY (%1$L::date[]) AND f.outlet_id = ANY (%2$L::integer[])
                  AND f.sku_id = ANY (%3$L::text[])
                GROUP BY 1, 2, 3),
            m AS (
                SELECT f.outlet_id, f.month_start, f.category, f.market_sales_rub AS mk
                FROM {src}.fact_market_monthly f
                WHERE f.month_start = ANY (%1$L::date[]) AND f.outlet_id = ANY (%2$L::integer[])
                  AND f.category = ANY (%4$L::text[]))
            SELECT outlet_id::text AS node_id, month_start, sum(b.s) AS s, sum(b.u) AS u, sum(b.pr) AS pr,
                   sum(m.mk) AS mk, sum(m.mk) FILTER (WHERE b.outlet_id IS NOT NULL) AS wd
            FROM b FULL JOIN m USING (outlet_id, month_start, category)
            GROUP BY 1, 2$q$, v_months, v_outlets, v_skus, v_cats);
        END IF;
    ELSE
        v_nodes := format($q$
            SELECT g.node_id, g.node_name, 'geo'::text AS node_type, g.level, g.level_name, g.manager_name,
                   g.manager_position, g.city_id, NULL::numeric AS latitude, NULL::numeric AS longitude
            FROM {schema}.geo_node g WHERE %s$q$,
            CASE WHEN p_scope = 'self' THEN format('g.node_id = %L', p_node) ELSE format('g.parent_id = %L', p_node) END);
        v_base := format($q$
            WITH nt AS (SELECT t.node_id, t.territory_id FROM {schema}.geo_node_territory t
                        WHERE t.node_id IN (SELECT n.node_id FROM nodes n)),
            u AS (
                SELECT nt.node_id, f.month_start, sum(f.sales_rub) AS s, sum(f.units) AS u, sum(f.pairs) AS pr,
                       0::numeric AS mk, 0::numeric AS wd
                FROM {schema}.fact_brand f JOIN nt USING (territory_id)
                WHERE f.month_start = ANY (%1$L::date[]) AND f.sku_id = ANY (%2$L::text[]) %3$s
                GROUP BY 1, 2
                UNION ALL
                SELECT nt.node_id, f.month_start, 0, 0, 0, sum(f.market_rub), 0
                FROM {schema}.fact_market f JOIN nt USING (territory_id)
                WHERE f.month_start = ANY (%1$L::date[]) AND f.category = ANY (%4$L::text[]) %3$s
                GROUP BY 1, 2
                UNION ALL
                SELECT nt.node_id, f.month_start, 0, 0, 0, 0, sum(f.wd_num_rub)
                FROM {schema}.fact_wd f JOIN nt USING (territory_id)
                WHERE f.month_start = ANY (%1$L::date[]) AND f.brand = %5$L AND f.product_level = %6$L
                  AND f.category = ANY (%4$L::text[]) %7$s %3$s
                GROUP BY 1, 2)
            SELECT node_id, month_start, sum(s) AS s, sum(u) AS u, sum(pr) AS pr, sum(mk) AS mk, sum(wd) AS wd
            FROM u GROUP BY 1, 2$q$,
            v_months, v_skus, v_chan, v_cats, v_brand, v_lvl,
            CASE WHEN v_pkey IS NULL THEN '' ELSE format('AND f.product_key = %L', v_pkey) END);
    END IF;

    v_win := $q$SELECT a.node_id, w.win, w.n, sum(a.s) AS s, sum(a.u)::numeric AS u, sum(a.pr)::numeric AS pr,
                         sum(a.mk) AS mk, sum(a.wd) AS wd
                  FROM base a JOIN wins w ON a.month_start BETWEEN w.ws AND w.we
                  GROUP BY 1, 2, 3$q$;
    IF p_groups IS NOT NULL THEN
        -- суммы точки по окну складываются в каждую её группу: так же, как точки складываются в территорию
        v_win := format($q$SELECT cl.grp AS node_id, x.win, x.n, sum(x.s) AS s, sum(x.u) AS u, sum(x.pr) AS pr,
                         sum(x.mk) AS mk, sum(x.wd) AS wd
                  FROM (%s) x JOIN cl ON cl.outlet_id::text = x.node_id
                  GROUP BY 1, 2, 3$q$, v_win);
    END IF;

    RETURN QUERY EXECUTE format($q$
        WITH %4$s nodes AS (SELECT z.node_id COLLATE "C" AS node_id, z.node_name, z.node_type, z.level, z.level_name,
                              z.manager_name, z.manager_position, z.city_id, z.latitude, z.longitude
                       FROM (%1$s) z),
        -- COLLATE "C": тысячи точек группируются по текстовому id, правила локали тут не нужны
        base AS (SELECT z.node_id COLLATE "C" AS node_id, z.month_start, z.s, z.u, z.pr, z.mk, z.wd FROM (%2$s) z),
        wins(win, ws, we, n) AS (VALUES %3$s),
        -- значения метрик в окне массивом в порядке ms; av — среднемесячные (short-term для ₽ и шт.
        -- при окнах разной длины). Массивы вместо разворота по метрикам: без сортировки сотен тысяч строк.
        wa AS (
            SELECT g.node_id, g.win,
                   ARRAY[coalesce(g.s, 0), coalesce(g.u, 0), coalesce(g.s, 0) / nullif(g.mk, 0),
                         coalesce(g.wd, 0) / nullif(g.mk, 0), g.u / nullif(g.pr, 0)] AS v,
                   ARRAY[coalesce(g.s, 0) / g.n, coalesce(g.u, 0) / g.n, coalesce(g.s, 0) / nullif(g.mk, 0),
                         coalesce(g.wd, 0) / nullif(g.mk, 0), g.u / nullif(g.pr, 0)] AS av
            FROM (%5$s) g),
        pn AS (
            SELECT wa.node_id,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'c'))[1:1] AS c,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'l'))[1:1] AS l,
                   (array_agg(wa.av) FILTER (WHERE wa.win = 'c'))[1:1] AS ca,
                   (array_agg(wa.av) FILTER (WHERE wa.win = 'p'))[1:1] AS pa,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'm0'))[1:1] AS m0,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'm1'))[1:1] AS m1,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'm12'))[1:1] AS m12,
                   (array_agg(wa.v) FILTER (WHERE wa.win = 'm13'))[1:1] AS m13
            FROM wa GROUP BY 1),
        pv AS (
            SELECT pn.node_id, x.*
            FROM pn, unnest(ARRAY['sell_out', 'volume', 'market_share', 'wd', 'velocity'],
                            pn.c, pn.l, pn.ca, pn.pa, pn.m0, pn.m1, pn.m12, pn.m13) x(metric, c, l, ca, pa, m0, m1, m12, m13)),
        calc AS (
            SELECT n.*, cm.metric, cm.sort AS msort, cm.higher_is_better AS hib,
                   cm.status_threshold AS sthr, cm.trend_threshold AS tthr,
                   CASE WHEN cm.yoy_kind = 'delta' THEN pv.c * 100 ELSE pv.c END AS value,
                   CASE WHEN cm.yoy_kind = 'delta' THEN (pv.c - pv.l) * 100
                        ELSE (pv.c / nullif(pv.l, 0) - 1) * 100 END AS yoy,
                   CASE WHEN cm.yoy_kind = 'delta' THEN (pv.ca - pv.pa) * 100
                        ELSE (pv.ca / nullif(pv.pa, 0) - 1) * 100 END AS short_term,
                   CASE WHEN cm.yoy_kind = 'delta' THEN ((pv.m0 - pv.m12) - (pv.m1 - pv.m13)) * 100
                        ELSE (pv.m0 / nullif(pv.m12, 0) - pv.m1 / nullif(pv.m13, 0)) * 100 END AS trend_value
            FROM nodes n CROSS JOIN {schema}.cfg_metric cm
            LEFT JOIN pv ON pv.node_id = n.node_id AND pv.metric = cm.metric)
        SELECT c.node_id, c.node_name, c.node_type, c.level, c.level_name, c.manager_name, c.manager_position,
               c.city_id, c.latitude, c.longitude, c.metric,
               round(c.value, 6), round(c.yoy, 4), round(c.short_term, 4), round(c.trend_value, 4),
               CASE WHEN c.yoy IS NULL THEN 'no_data'
                    WHEN abs(c.yoy) <= c.sthr THEN 'neutral'
                    WHEN (c.yoy > 0) = c.hib THEN 'positive' ELSE 'negative' END,
               CASE WHEN c.trend_value IS NULL THEN 'no_data'
                    WHEN abs(c.trend_value) <= c.tthr THEN 'flat'
                    WHEN (c.trend_value > 0) = c.hib THEN 'up' ELSE 'down' END
        FROM calc c
        ORDER BY c.node_name COLLATE "C", c.node_id, c.msort$q$, v_nodes, v_base, v_wins, v_cl, v_win)
        USING p_groups;
END
$fn$;
