-- API страницы Ауревии (scenario.yaml → api): функции (p jsonb) RETURNS json|jsonb, которые web отдаёт ручкой
-- /api/aurevia/fn/<имя>. Логика перенесена из прежних ручек платформы /meta, /filters, /screen, /groups:
-- ответы (экран — node_self + node_children) совпадают с ними по данным. Неверный параметр — invalid_parameter_value (web отвечает 422).
-- Ставится после interfaces.sql: опирается на metric_values, group_values, cfg_dashboard и node_feature (marts.sql, заполняет hooks.export).

CREATE OR REPLACE FUNCTION {mart}.api_error(p_msg text) RETURNS void
LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION '%', p_msg USING ERRCODE = 'invalid_parameter_value';
END
$fn$;

CREATE OR REPLACE FUNCTION {mart}.dashboard() RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT value::jsonb FROM {mart}.cfg_dashboard WHERE key = 'dashboard'
$$;

-- Варианты фильтров из их таблиц-источников (dashboard.yaml → filters): value, text, parents — значения
-- фильтров, от которых зависит этот (depends_on), context — подпись группы. Порядок — order (по умолчанию text);
-- дубли по (value, parents) схлопываются в первое вхождение.
CREATE OR REPLACE FUNCTION {mart}.filter_options() RETURNS jsonb
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_filters jsonb := coalesce({mart}.dashboard() -> 'filters', '{}');
    v_key     text;
    v_f       jsonb;
    v_text    text;
    v_cols    text[];
    v_order   text[];
    v_deps    text[];     -- колонки фильтров-родителей
    v_parents text;       -- jsonb_build_object('<фильтр>', <колонка>, …)
    v_obj     text;
    v_opts    jsonb;
    v_out     jsonb := '{}';
BEGIN
    FOR v_key, v_f IN SELECT * FROM jsonb_each(v_filters) LOOP
        v_text := coalesce(v_f ->> 'text', v_f ->> 'value');
        SELECT coalesce(array_agg(v_filters -> d ->> 'value' ORDER BY o), '{}'),
               coalesce('jsonb_build_object(' || string_agg(quote_literal(d) || ', ' || quote_ident(v_filters -> d ->> 'value'), ', ' ORDER BY o) || ')',
                        '''{}''::jsonb')
          INTO v_deps, v_parents
          FROM jsonb_array_elements_text(coalesce(v_f -> 'depends_on', '[]')) WITH ORDINALITY x(d, o);
        v_order := coalesce(ARRAY(SELECT jsonb_array_elements_text(v_f -> 'order')), ARRAY[v_text]);
        IF cardinality(v_order) = 0 THEN
            v_order := ARRAY[v_text];
        END IF;
        v_cols := ARRAY[v_f ->> 'value', v_text] || v_deps
                  || CASE WHEN v_f ? 'context' THEN ARRAY[v_f ->> 'context'] ELSE '{}' END || v_order;
        SELECT array_agg(c ORDER BY o) INTO v_cols
          FROM (SELECT c, min(o) o FROM unnest(v_cols) WITH ORDINALITY u(c, o) GROUP BY c) s;
        v_obj := format('jsonb_build_object(''value'', %I, ''text'', %I, ''parents'', %s%s)',
                        v_f ->> 'value', v_text, v_parents,
                        CASE WHEN v_f ? 'context' THEN format(', ''context'', %I', v_f ->> 'context') ELSE '' END);
        EXECUTE format($q$
            WITH d AS (SELECT DISTINCT %1$s FROM {mart}.%2$I),
                 r AS (SELECT d.*, row_number() OVER (ORDER BY %3$s) AS rn__ FROM d),
                 f AS (SELECT DISTINCT ON (%4$s) * FROM r ORDER BY %4$s, rn__)
            SELECT coalesce(jsonb_agg(%5$s ORDER BY rn__), '[]') FROM f$q$,
            (SELECT string_agg(quote_ident(c), ', ') FROM unnest(v_cols) c),
            v_f ->> 'source',
            (SELECT string_agg(quote_ident(c), ', ') FROM unnest(v_order) c),
            (SELECT string_agg(quote_ident(c), ', ') FROM unnest(ARRAY[v_f ->> 'value'] || v_deps) c),
            v_obj)
          INTO v_opts;
        v_out := v_out || jsonb_build_object(v_key, v_opts);
    END LOOP;
    RETURN v_out;
END
$fn$;

-- page: данные страницы, которых нет в конфиге: границы периода, пороги метрик, корни иерархий, варианты фильтров.
CREATE OR REPLACE FUNCTION {mart}.page(p jsonb) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'period', (SELECT value FROM {mart}.meta WHERE key = 'period'),
        'thresholds', (SELECT jsonb_object_agg(metric, jsonb_build_object(
                           'status_threshold', status_threshold::float, 'trend_threshold', trend_threshold::float))
                       FROM {mart}.cfg_metric),
        'roots', (SELECT jsonb_object_agg(view, node_id) FROM {mart}.geo_node WHERE parent_id IS NULL),
        'filters', {mart}.filter_options())
$$;

-- Контекст экрана по dashboard.yaml: view, узел этого view, период, месяц, фильтры view с известными значениями.
-- Возвращает фильтры без пустых значений — как их получает metric_values.
CREATE OR REPLACE FUNCTION {mart}.screen_filters(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_dash    jsonb := {mart}.dashboard();
    v_view    jsonb := v_dash -> 'views' -> (p ->> 'view');
    v_periods jsonb := coalesce(v_dash -> 'periods', '["month", "quarter", "ytd", "mat"]');
    v_flt     jsonb;
    v_bad     text;
    v_opts    jsonb;
BEGIN
    IF v_view IS NULL THEN
        PERFORM {mart}.api_error(format('Нет view %s', p ->> 'view'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM {mart}.geo_node WHERE node_id = p ->> 'node' AND view = v_view ->> 'hierarchy') THEN
        PERFORM {mart}.api_error(format('Нет узла %s в view %s', p ->> 'node', p ->> 'view'));
    END IF;
    IF NOT v_periods ? (p ->> 'period') THEN
        PERFORM {mart}.api_error(format('period — одно из %s', v_periods));
    END IF;
    IF coalesce(p ->> 'month', '') !~ '^\d{4}-\d{2}-01$' THEN
        PERFORM {mart}.api_error('month — первое число месяца');
    END IF;
    SELECT coalesce(jsonb_object_agg(key, value), '{}') INTO v_flt
      FROM jsonb_each_text(coalesce(p -> 'filters', '{}')) WHERE value <> '';
    SELECT string_agg(k, ', ') INTO v_bad FROM jsonb_object_keys(v_flt) k
     WHERE NOT (v_view -> 'filters') ? k;
    IF v_bad IS NOT NULL THEN
        PERFORM {mart}.api_error(format('Фильтры %s недоступны во view %s (доступны: %s)', v_bad, p ->> 'view',
                                        v_view -> 'filters'));
    END IF;
    IF v_flt <> '{}' THEN
        v_opts := {mart}.filter_options();
        SELECT string_agg(f.key || '=' || f.value, ', ') INTO v_bad FROM jsonb_each_text(v_flt) f
         WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v_opts -> f.key) o WHERE o ->> 'value' = f.value);
        IF v_bad IS NOT NULL THEN  -- иначе опечатка в значении даёт «нет данных», а не ошибку
            PERFORM {mart}.api_error(format('Нет таких значений фильтров: %s', v_bad));
        END IF;
    END IF;
    RETURN v_flt;
END
$fn$;

-- Узлы с метриками по metric_values: {id, name, type, level, level_name, manager_*, lat, lon, metrics} в порядке
-- строк metric_values; p_metrics — только эти метрики (NULL — все). p_kids — дочерние узлы экрана: ещё
-- has_children (в узел можно провалиться) и no_data. json, а не jsonb: у листа 15 тыс. точек, сборка jsonb
-- заметно медленнее.
CREATE OR REPLACE FUNCTION {mart}.node_rows(p_node text, p_scope text, p_period text, p_month date, p_filters jsonb,
                                          p_metrics jsonb DEFAULT NULL, p_kids boolean DEFAULT false) RETURNS json
LANGUAGE sql STABLE AS $$
    WITH m AS (SELECT *, row_number() OVER () AS ord
               FROM {mart}.metric_values(p_node, p_scope, p_period, p_month, p_filters)),
    n AS (SELECT node_id, min(ord) AS ord,
                 coalesce(bool_and(status = 'no_data') FILTER (WHERE p_metrics IS NULL OR p_metrics ? metric), true) AS no_data,
                 min(node_name) AS node_name, min(node_type) AS node_type, min(level) AS level,
                 min(level_name) AS level_name, min(manager_name) AS manager_name,
                 min(manager_position) AS manager_position, min(latitude)::float AS lat, min(longitude)::float AS lon,
                 coalesce(json_object_agg(metric, json_build_object(
                     'value', value::float, 'yoy', yoy::float, 'short_term', short_term::float,
                     'trend_value', trend_value::float, 'status', status, 'trend', trend))
                     FILTER (WHERE p_metrics IS NULL OR p_metrics ? metric), '{}') AS metrics
          FROM m GROUP BY node_id)
    SELECT coalesce(json_agg(CASE WHEN p_kids THEN json_build_object(
               'id', n.node_id, 'name', n.node_name, 'type', n.node_type, 'level', n.level,
               'level_name', n.level_name, 'manager_name', n.manager_name, 'manager_position', n.manager_position,
               'lat', n.lat, 'lon', n.lon, 'metrics', n.metrics,
               'has_children', CASE WHEN n.node_type = 'outlet' THEN false ELSE g.is_leaf OR EXISTS (
                   SELECT 1 FROM {mart}.geo_node c WHERE c.parent_id = n.node_id) END,
               'no_data', n.no_data)
           ELSE json_build_object(
               'id', n.node_id, 'name', n.node_name, 'type', n.node_type, 'level', n.level,
               'level_name', n.level_name, 'manager_name', n.manager_name, 'manager_position', n.manager_position,
               'lat', n.lat, 'lon', n.lon, 'metrics', n.metrics) END
           ORDER BY n.ord), '[]')
    FROM n LEFT JOIN {mart}.geo_node g ON g.node_id = n.node_id
$$;

-- Экран страницы — два вызова, которые фронтенд делает параллельно (как прежняя ручка /screen): node_self — узел
-- с метриками, breadcrumb и контур; node_children — дочерние узлы с метриками и их геометрия. Если в узле после
-- фильтров нет данных, фронтенд поднимается к родителю (parent_id) и повторяет оба вызова.
CREATE OR REPLACE FUNCTION {mart}.node_self(p jsonb) RETURNS json
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_flt  jsonb := {mart}.screen_filters(p);
    v_node text := p ->> 'node';
    v_path json;
BEGIN
    WITH RECURSIVE up AS (
        SELECT node_id, parent_id, node_name, level_name, 0 AS d FROM {mart}.geo_node WHERE node_id = v_node
        UNION ALL
        SELECT g.node_id, g.parent_id, g.node_name, g.level_name, up.d + 1
        FROM {mart}.geo_node g JOIN up ON g.node_id = up.parent_id)
    SELECT json_agg(json_build_object('id', node_id, 'name', node_name, 'level_name', level_name) ORDER BY d DESC)
      INTO v_path FROM up;
    RETURN json_build_object(
        'node', ({mart}.node_rows(v_node, 'self', p ->> 'period', (p ->> 'month')::date, v_flt) -> 0)::jsonb
                || '{"has_children": true}',
        'parent_id', (SELECT parent_id FROM {mart}.geo_node WHERE node_id = v_node),
        'path', v_path,
        'outline', (SELECT feature FROM {mart}.node_feature WHERE node_id = v_node));
END
$fn$;

CREATE OR REPLACE FUNCTION {mart}.node_children(p jsonb) RETURNS json
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_flt  jsonb := {mart}.screen_filters(p);
    v_node text := p ->> 'node';
    v_leaf boolean := (SELECT is_leaf FROM {mart}.geo_node WHERE node_id = v_node);
    v_kids json;
BEGIN
    -- у листа дети — точки: тысячи узлов, только метрики view
    v_kids := {mart}.node_rows(v_node, 'children', p ->> 'period', (p ->> 'month')::date, v_flt,
                               CASE WHEN v_leaf THEN {mart}.dashboard() -> 'views' -> (p ->> 'view') -> 'metrics' END,
                               true);
    RETURN json_build_object(
        'child_type', CASE WHEN v_leaf THEN 'outlet' ELSE 'geo' END,
        'children', v_kids,
        'geometry', CASE WHEN v_leaf THEN NULL ELSE json_build_object(
            'type', 'FeatureCollection',
            'features', (SELECT coalesce(json_agg(f.feature ORDER BY o), '[]')
                         FROM json_array_elements(v_kids) WITH ORDINALITY e(k, o)
                         JOIN {mart}.node_feature f ON f.node_id = k ->> 'id')) END);
END
$fn$;

-- groups: метрики и ответственный групп точек листа (кластеры карты всех масштабов) по group_values; p.groups —
-- дерево «точка или группа → родительская группа». Только метрики view.
CREATE OR REPLACE FUNCTION {mart}.groups(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_flt    jsonb := {mart}.screen_filters(p);
    v_view   jsonb := {mart}.dashboard() -> 'views' -> (p ->> 'view');
    v_groups jsonb := p -> 'groups';
    v_n      int;
BEGIN
    IF jsonb_typeof(v_groups) IS DISTINCT FROM 'object' THEN
        PERFORM {mart}.api_error('groups — объект «точка или группа → группа»');
    END IF;
    IF NOT (SELECT is_leaf FROM {mart}.geo_node WHERE node_id = p ->> 'node') THEN
        PERFORM {mart}.api_error(format('Узел %s — не лист: у него нет точек', p ->> 'node'));
    END IF;
    SELECT count(*) INTO v_n FROM jsonb_object_keys(v_groups);
    IF v_n > 200000 THEN  -- ~2 ребра на точку, крупнейший лист — 15 тыс. точек
        PERFORM {mart}.api_error(format('Слишком большое дерево групп: %s > 200000', v_n));
    END IF;
    RETURN (
        SELECT coalesce(jsonb_object_agg(node_id, j), '{}') FROM (
            SELECT node_id, jsonb_build_object(
                       'manager_name', min(manager_name), 'manager_position', min(manager_position),
                       'metrics', coalesce(jsonb_object_agg(metric, jsonb_build_object(
                           'value', value::float, 'yoy', yoy::float, 'short_term', short_term::float,
                           'trend_value', trend_value::float, 'status', status, 'trend', trend))
                           FILTER (WHERE (v_view -> 'metrics') ? metric), '{}')) AS j
            FROM {mart}.group_values(p ->> 'node', p ->> 'period', (p ->> 'month')::date, v_flt, v_groups)
            GROUP BY node_id) s);
END
$fn$;
