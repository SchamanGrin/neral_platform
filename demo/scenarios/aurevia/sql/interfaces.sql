-- Интерфейсы данных платформы (docs/platform-design.md, раздел 4) поверх витрин Ауревии в {schema}.
-- Создаются вместе с функцией kpi: на staging и повторно в рабочей схеме после подмены.

-- hierarchy: узлы иерархий cd (зона → регион → территория) и ce (ФО → субъект → город); листья → точки.
CREATE OR REPLACE VIEW {schema}.hierarchy AS
SELECT node_id, parent_id, view, level, level_name, node_name, is_leaf, manager_name, manager_position
FROM {schema}.geo_node;

-- metric_values: узел × метрика. Фильтры — один jsonb с ключами из dashboard.yaml → filters;
-- неизвестный ключ — ошибка (опечатка в фильтре не должна молча давать нефильтрованные цифры).
CREATE OR REPLACE FUNCTION {schema}.metric_values(
    p_node    text,
    p_scope   text,
    p_period  text,
    p_month   date,
    p_filters jsonb DEFAULT '{}')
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
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    v_bad text;
BEGIN
    SELECT string_agg(k, ', ') INTO v_bad FROM jsonb_object_keys(coalesce(p_filters, '{}')) k
    WHERE k NOT IN ('brand', 'category', 'subcategory_key', 'sku', 'channel', 'retailer');
    IF v_bad IS NOT NULL THEN
        RAISE EXCEPTION 'metric_values: неизвестные фильтры: %', v_bad USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN QUERY SELECT * FROM {schema}.kpi(
        p_node, p_scope, p_period, p_month,
        p_filters ->> 'brand', p_filters ->> 'category', p_filters ->> 'subcategory_key', p_filters ->> 'sku',
        (p_filters ->> 'channel')::smallint, (p_filters ->> 'retailer')::smallint);
END
$fn$;

-- group_values: группы точек листа (кластеры карты) × метрика. p_groups — {"<точка или группа>": "<группа>"};
-- метрики группы — те же формулы по суммам её точек, ответственный — общий руководитель их территорий.
CREATE OR REPLACE FUNCTION {schema}.group_values(
    p_node    text,
    p_period  text,
    p_month   date,
    p_filters jsonb,
    p_groups  jsonb)
RETURNS TABLE (
    node_id          text,
    manager_name     text,
    manager_position text,
    metric           text,
    value            numeric,
    yoy              numeric,
    short_term       numeric,
    trend_value      numeric,
    status           text,
    trend            text)
LANGUAGE plpgsql STABLE AS $fn$
BEGIN
    PERFORM 1 FROM jsonb_object_keys(coalesce(p_filters, '{}')) k
    WHERE k NOT IN ('brand', 'category', 'subcategory_key', 'sku', 'channel', 'retailer');
    IF FOUND THEN
        RAISE EXCEPTION 'group_values: неизвестные фильтры' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN QUERY SELECT k.node_id, k.manager_name, k.manager_position, k.metric, k.value, k.yoy, k.short_term,
                        k.trend_value, k.status, k.trend
    FROM {schema}.kpi(
        p_node, 'children', p_period, p_month,
        p_filters ->> 'brand', p_filters ->> 'category', p_filters ->> 'subcategory_key', p_filters ->> 'sku',
        (p_filters ->> 'channel')::smallint, (p_filters ->> 'retailer')::smallint, p_groups) k;
END
$fn$;
