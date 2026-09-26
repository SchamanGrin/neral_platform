-- Витрины сценария в {schema} (staging витрин) из сырого слоя {src}. Функции — отдельно, в interfaces.sql.

CREATE SCHEMA {schema};

-- meta: период данных (интерфейс meta)
CREATE TABLE {schema}.meta (key text PRIMARY KEY, value jsonb NOT NULL);
INSERT INTO {schema}.meta
SELECT 'period', jsonb_build_object('min_month', min(month_start), 'max_month', max(month_start))
FROM {src}.fact_sales_monthly;

-- пороги статуса и стрелки по метрикам (заполняет hooks.build_marts из config.yaml)
CREATE TABLE {schema}.cfg_metric (
    metric            text PRIMARY KEY,
    higher_is_better  boolean NOT NULL,
    status_threshold  numeric NOT NULL,
    trend_threshold   numeric NOT NULL
);

-- hierarchy: сеть → регион → магазин. is_leaf = у узла дети-точки; у магазинов их нет — узел конечный.
CREATE TABLE {schema}.hierarchy (
    node_id    text PRIMARY KEY,
    parent_id  text,
    view       text NOT NULL,
    level      smallint NOT NULL,
    level_name text NOT NULL,
    node_name  text NOT NULL,
    is_leaf    boolean NOT NULL
);
INSERT INTO {schema}.hierarchy VALUES ('co', NULL, 'main', 1, 'Сеть', 'Вся сеть', false);
INSERT INTO {schema}.hierarchy
SELECT 'r:' || region_id, 'co', 'main', 2, 'Регион', region_name, false FROM {src}.dim_region;
INSERT INTO {schema}.hierarchy
SELECT 's:' || store_id, 'r:' || region_id, 'main', 3, 'Магазин', store_name, false FROM {src}.dim_store;

-- узел → магазины под ним (включая сам магазин): агрегация любого узла одним соединением
CREATE TABLE {schema}.node_store (node_id text NOT NULL, store_id smallint NOT NULL, PRIMARY KEY (node_id, store_id));
INSERT INTO {schema}.node_store
SELECT 'co', store_id FROM {src}.dim_store
UNION ALL SELECT 'r:' || region_id, store_id FROM {src}.dim_store
UNION ALL SELECT 's:' || store_id, store_id FROM {src}.dim_store;

-- источник фильтра category (интерфейс filter_options)
CREATE TABLE {schema}.dim_category AS SELECT category_id, category_name FROM {src}.dim_category;

-- факт витрины: месяц × магазин × категория
CREATE TABLE {schema}.fact_sales AS
SELECT month_start, store_id, category_id, revenue, checks FROM {src}.fact_sales_monthly;
CREATE INDEX ON {schema}.fact_sales (month_start, store_id);
ANALYZE {schema}.fact_sales;
