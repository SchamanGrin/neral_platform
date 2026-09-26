-- Витрины дашборда Neral demo. {mart} — схема сборки (aurevia_mart_staging), {raw} — схема датасета (aurevia_raw).
-- Все факты аддитивны по месяцам, территориям и сетям: KPI любого среза = отношение сумм (контракт метрик).
-- Функции KPI создаются отдельно (sql/marts_kpi.sql) уже в рабочей схеме, после подмены.

DROP SCHEMA IF EXISTS {mart} CASCADE;
CREATE SCHEMA {mart};

-- ---------------------------------------------------------------- справочники

CREATE TABLE {mart}.meta (
    key   text PRIMARY KEY,
    value jsonb NOT NULL
);

-- Пороги цвета и стрелки; заполняются из config.yaml (metrics.*_threshold_pp).
CREATE TABLE {mart}.cfg_metric (
    metric            text PRIMARY KEY,
    metric_name       text NOT NULL,
    yoy_kind          text NOT NULL CHECK (yoy_kind IN ('growth', 'delta')),
    value_unit        text NOT NULL,
    yoy_unit          text NOT NULL,
    higher_is_better  boolean NOT NULL,
    status_threshold  numeric NOT NULL,
    trend_threshold   numeric NOT NULL,
    sort              smallint NOT NULL
);

CREATE TABLE {mart}.cfg_view_metric (
    view   text NOT NULL,
    metric text NOT NULL REFERENCES {mart}.cfg_metric,
    sort   smallint NOT NULL,
    PRIMARY KEY (view, metric)
);

-- subcategory_key уникален: одинаковые подкатегории есть в разных категориях («Маски», «Восстановление барьера»).
CREATE TABLE {mart}.dim_product AS
SELECT sku_id, sku_name, brand, category, subcategory, category || ' / ' || subcategory AS subcategory_key
FROM {raw}.dim_sku;
ALTER TABLE {mart}.dim_product ADD PRIMARY KEY (sku_id);

CREATE TABLE {mart}.dim_retailer AS
SELECT r.retailer_id, r.retailer_name, r.channel_id, c.channel_name
FROM {raw}.dim_retailer r JOIN {raw}.dim_channel c USING (channel_id);
ALTER TABLE {mart}.dim_retailer ADD PRIMARY KEY (retailer_id);

CREATE TABLE {mart}.dim_outlet AS
SELECT o.outlet_id, o.outlet_name, o.address, o.latitude, o.longitude, o.retailer_id, r.channel_id,
       o.city_id, b.commercial_unit_id AS territory_id
FROM {raw}.dim_outlet o
JOIN {raw}.dim_retailer r USING (retailer_id)
JOIN {raw}.bridge_outlet_commercial_unit b USING (outlet_id);
ALTER TABLE {mart}.dim_outlet ADD PRIMARY KEY (outlet_id);
CREATE INDEX ON {mart}.dim_outlet (territory_id);

-- ---------------------------------------------------------------- география
-- Узлы обеих иерархий. Лист — последний полигональный уровень, ниже него точки (outlet).
-- cd: Россия → зона → регион → территория продаж (каждая территория лежит в одном городе, город — атрибут).
-- ce: Россия → федеральный округ → субъект РФ → город.
CREATE TABLE {mart}.geo_node (
    node_id          text PRIMARY KEY,
    view             text NOT NULL CHECK (view IN ('cd', 'ce')),
    level            smallint NOT NULL,
    level_name       text NOT NULL,
    parent_id        text REFERENCES {mart}.geo_node,
    node_name        text NOT NULL,
    manager_name     text,
    manager_position text,
    city_id          smallint,
    is_leaf          boolean NOT NULL
);

INSERT INTO {mart}.geo_node
SELECT CASE WHEN u.level = 1 THEN 'cd' ELSE 'cd:' || u.commercial_unit_id END, 'cd', u.level, u.level_name,
       CASE WHEN u.level = 2 THEN 'cd' WHEN u.level > 2 THEN 'cd:' || u.parent_commercial_unit_id END,
       u.unit_name, u.manager_name, u.manager_position,
       (SELECT min(o.city_id) FROM {raw}.bridge_outlet_commercial_unit b JOIN {raw}.dim_outlet o USING (outlet_id)
        WHERE b.commercial_unit_id = u.commercial_unit_id AND u.level = 4),
       u.level = 4
FROM {raw}.dim_commercial_unit u
ORDER BY u.level;

CREATE TEMP TABLE ce_ids AS
SELECT city_id, city_name, subject_name, federal_district,
       dense_rank() OVER (ORDER BY federal_district) AS fd_id,
       dense_rank() OVER (ORDER BY subject_name) AS sj_id
FROM {raw}.dim_geography;

INSERT INTO {mart}.geo_node VALUES ('ce', 'ce', 1, 'Россия', NULL, 'Россия', NULL, NULL, NULL, false);
INSERT INTO {mart}.geo_node
SELECT DISTINCT 'ce:fd' || fd_id, 'ce', 2, 'Федеральный округ', 'ce', federal_district || ' ФО', NULL, NULL, NULL::smallint, false
FROM ce_ids;
INSERT INTO {mart}.geo_node
SELECT DISTINCT 'ce:sj' || sj_id, 'ce', 3, 'Субъект РФ', 'ce:fd' || fd_id, subject_name, NULL, NULL, NULL::smallint, false
FROM ce_ids;
INSERT INTO {mart}.geo_node
SELECT 'ce:ct' || city_id, 'ce', 4, 'Город', 'ce:sj' || sj_id, city_name, NULL, NULL, city_id, true
FROM ce_ids;

-- Какие территории продаж входят в узел (замыкание по иерархии; территория — атом агрегации витрин).
CREATE TABLE {mart}.geo_node_territory (
    node_id      text NOT NULL REFERENCES {mart}.geo_node,
    territory_id integer NOT NULL,
    PRIMARY KEY (node_id, territory_id)
);

INSERT INTO {mart}.geo_node_territory
WITH RECURSIVE t AS (
    SELECT u.commercial_unit_id AS territory_id, u.commercial_unit_id AS unit_id, u.parent_commercial_unit_id AS parent_id, u.level
    FROM {raw}.dim_commercial_unit u WHERE u.level = 4
    UNION ALL
    SELECT t.territory_id, p.commercial_unit_id, p.parent_commercial_unit_id, p.level
    FROM t JOIN {raw}.dim_commercial_unit p ON p.commercial_unit_id = t.parent_id
)
SELECT CASE WHEN level = 1 THEN 'cd' ELSE 'cd:' || unit_id END, territory_id FROM t;

INSERT INTO {mart}.geo_node_territory
SELECT DISTINCT n.node_id, o.territory_id
FROM {mart}.dim_outlet o
JOIN ce_ids c USING (city_id)
JOIN LATERAL (VALUES ('ce'), ('ce:fd' || c.fd_id), ('ce:sj' || c.sj_id), ('ce:ct' || c.city_id)) n(node_id) ON true;

-- ---------------------------------------------------------------- факты

-- Бренд: месяц × территория × сеть × SKU. pairs — число пар «точка × SKU» с продажами (знаменатель Velocity).
CREATE TABLE {mart}.fact_brand AS
SELECT f.month_start, o.territory_id, o.retailer_id, o.channel_id,
       p.brand, p.category, p.subcategory_key, f.sku_id,
       sum(f.brand_sales_rub) AS sales_rub, sum(f.brand_units)::bigint AS units, count(*)::integer AS pairs
FROM {raw}.fact_brand_sales_monthly f
JOIN {mart}.dim_outlet o USING (outlet_id)
JOIN {mart}.dim_product p USING (sku_id)
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8;

-- Рынок: месяц × территория × сеть × категория. Знаменатель Market Share и WD.
CREATE TABLE {mart}.fact_market AS
SELECT m.month_start, o.territory_id, o.retailer_id, o.channel_id, m.category,
       sum(m.market_sales_rub) AS market_rub
FROM {raw}.fact_market_monthly m
JOIN {mart}.dim_outlet o USING (outlet_id)
GROUP BY 1, 2, 3, 4, 5;

-- Числитель WD: Σ M[o,c,m] по точкам, где продавался хотя бы один SKU набора.
-- Не аддитивен по SKU, поэтому считается на трёх уровнях продукта. Бренд целиком = сумма строк уровня category.
CREATE TEMP TABLE presence AS
SELECT f.month_start, f.outlet_id, o.territory_id, o.retailer_id, o.channel_id,
       p.brand, p.category, p.subcategory_key, f.sku_id, m.market_sales_rub AS m
FROM {raw}.fact_brand_sales_monthly f
JOIN {mart}.dim_outlet o USING (outlet_id)
JOIN {mart}.dim_product p USING (sku_id)
JOIN {raw}.fact_market_monthly m ON m.month_start = f.month_start AND m.outlet_id = f.outlet_id AND m.category = p.category;

CREATE TABLE {mart}.fact_wd (
    month_start   date NOT NULL,
    territory_id  integer NOT NULL,
    retailer_id   smallint NOT NULL,
    channel_id    smallint NOT NULL,
    brand         text NOT NULL,
    category      text NOT NULL,
    product_level text NOT NULL CHECK (product_level IN ('category', 'subcategory', 'sku')),
    product_key   text NOT NULL,
    wd_num_rub    numeric NOT NULL
);

INSERT INTO {mart}.fact_wd
SELECT month_start, territory_id, retailer_id, channel_id, brand, category, 'sku', sku_id, sum(m)
FROM presence GROUP BY 1, 2, 3, 4, 5, 6, 8;

INSERT INTO {mart}.fact_wd
SELECT month_start, territory_id, retailer_id, channel_id, brand, category, 'subcategory', subcategory_key, sum(m)
FROM (SELECT DISTINCT month_start, outlet_id, territory_id, retailer_id, channel_id, brand, category, subcategory_key, m
      FROM presence) x
GROUP BY 1, 2, 3, 4, 5, 6, 8;

INSERT INTO {mart}.fact_wd
SELECT month_start, territory_id, retailer_id, channel_id, brand, category, 'category', category, sum(m)
FROM (SELECT DISTINCT month_start, outlet_id, territory_id, retailer_id, channel_id, brand, category, m
      FROM presence) x
GROUP BY 1, 2, 3, 4, 5, 6, 8;

-- Точки: месяц × точка × категория, рынок и бренд в одной строке. Физически упорядочена по территории
-- и месяцу — точки одной территории читаются подряд. Используется на уровне точек без фильтра
-- подкатегории / SKU (с ним — сырые факты: фильтр по SKU и так отсекает большую часть строк).
CREATE TABLE {mart}.dim_category AS
SELECT row_number() OVER (ORDER BY category)::smallint AS category_id, category
FROM (SELECT DISTINCT category FROM {raw}.fact_market_monthly) c;
ALTER TABLE {mart}.dim_category ADD PRIMARY KEY (category_id);

CREATE TABLE {mart}.fact_outlet AS
WITH b AS (
    SELECT month_start, outlet_id, category, sum(sales) AS sales_rub, sum(units) AS units, count(*) AS pairs
    FROM (SELECT f.month_start, f.outlet_id, p.category, f.brand_sales_rub AS sales, f.brand_units AS units
          FROM {raw}.fact_brand_sales_monthly f JOIN {mart}.dim_product p USING (sku_id)
          WHERE p.brand = (SELECT min(brand) FROM {mart}.dim_product)) x
    GROUP BY 1, 2, 3)
SELECT month_start, o.territory_id, outlet_id, c.category_id,
       coalesce(b.sales_rub, 0) AS sales_rub, coalesce(b.units, 0)::integer AS units, coalesce(b.pairs, 0)::integer AS pairs,
       coalesce(m.market_sales_rub, 0) AS market_rub,
       CASE WHEN b.outlet_id IS NOT NULL THEN coalesce(m.market_sales_rub, 0) ELSE 0 END AS wd_num_rub
FROM b FULL JOIN {raw}.fact_market_monthly m USING (month_start, outlet_id, category)
JOIN {mart}.dim_category c USING (category)
JOIN {mart}.dim_outlet o USING (outlet_id)
ORDER BY o.territory_id, month_start, outlet_id;
CREATE INDEX ON {mart}.fact_outlet (territory_id, month_start);

DROP TABLE presence;
DROP TABLE ce_ids;

CREATE INDEX ON {mart}.fact_brand (month_start);
CREATE INDEX ON {mart}.fact_market (month_start);
CREATE INDEX ON {mart}.fact_wd (product_level, product_key, month_start);

INSERT INTO {mart}.meta
SELECT 'period', jsonb_build_object('min_month', min(month_start), 'max_month', max(month_start)) FROM {mart}.fact_brand;
INSERT INTO {mart}.meta
SELECT 'default_brand', to_jsonb(min(brand)) FROM {mart}.dim_product;

ANALYZE {mart}.fact_brand;
ANALYZE {mart}.fact_market;
ANALYZE {mart}.fact_wd;
ANALYZE {mart}.geo_node;
ANALYZE {mart}.geo_node_territory;
ANALYZE {mart}.dim_outlet;
ANALYZE {mart}.fact_outlet;

-- Геометрия узлов для экрана (функция screen в api.sql): полигон узла и координаты подписи. Заполняет
-- hooks.export из nodes.geojson после его выгрузки.
CREATE TABLE {mart}.node_feature (node_id text PRIMARY KEY, feature jsonb NOT NULL);
