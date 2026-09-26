-- Витрины сценария в {mart} (staging витрин) из сырого слоя {raw}. Функции — отдельно, в interfaces.sql.

CREATE SCHEMA {mart};

-- meta: период данных (интерфейс meta)
CREATE TABLE {mart}.meta (key text PRIMARY KEY, value jsonb NOT NULL);
INSERT INTO {mart}.meta
SELECT 'period', jsonb_build_object('min_month', min(month_start), 'max_month', max(month_start))
FROM {raw}.fact_sales_monthly;

-- пороги статуса и стрелки по метрикам (заполняет hooks.build_marts из config.yaml)
CREATE TABLE {mart}.cfg_metric (
    metric            text PRIMARY KEY,
    higher_is_better  boolean NOT NULL,
    status_threshold  numeric NOT NULL,
    trend_threshold   numeric NOT NULL
);

-- hierarchy: сеть → регион → магазин. is_leaf = у узла дети-точки; у магазинов их нет — узел конечный.
CREATE TABLE {mart}.hierarchy (
    node_id    text PRIMARY KEY,
    parent_id  text,
    view       text NOT NULL,
    level      smallint NOT NULL,
    level_name text NOT NULL,
    node_name  text NOT NULL,
    is_leaf    boolean NOT NULL
);
INSERT INTO {mart}.hierarchy VALUES ('co', NULL, 'main', 1, 'Сеть', 'Вся сеть', false);
INSERT INTO {mart}.hierarchy
SELECT 'r:' || region_id, 'co', 'main', 2, 'Регион', region_name, false FROM {raw}.dim_region;
INSERT INTO {mart}.hierarchy
SELECT 's:' || store_id, 'r:' || region_id, 'main', 3, 'Магазин', store_name, false FROM {raw}.dim_store;

-- узел → магазины под ним (включая сам магазин): агрегация любого узла одним соединением
CREATE TABLE {mart}.node_store (node_id text NOT NULL, store_id smallint NOT NULL, PRIMARY KEY (node_id, store_id));
INSERT INTO {mart}.node_store
SELECT 'co', store_id FROM {raw}.dim_store
UNION ALL SELECT 'r:' || region_id, store_id FROM {raw}.dim_store
UNION ALL SELECT 's:' || store_id, store_id FROM {raw}.dim_store;

-- источник фильтра category (интерфейс filter_options)
CREATE TABLE {mart}.dim_category AS SELECT category_id, category_name FROM {raw}.dim_category;

-- факт витрины: месяц × магазин × категория
CREATE TABLE {mart}.fact_sales AS
SELECT month_start, store_id, category_id, revenue, checks FROM {raw}.fact_sales_monthly;
CREATE INDEX ON {mart}.fact_sales (month_start, store_id);
ANALYZE {mart}.fact_sales;
