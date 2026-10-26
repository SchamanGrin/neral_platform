-- Сырой слой сценария. {schema} — staging-схема сырых данных (платформа подменит её на рабочую после проверок).
-- Грейн каждой таблицы — в комментарии. Нет продаж — нет строки (не ноль).

CREATE SCHEMA {schema};

CREATE TABLE {schema}.dim_region (           -- регион сети
    region_id   smallint PRIMARY KEY,
    region_name text NOT NULL
);

CREATE TABLE {schema}.dim_store (            -- магазин
    store_id   smallint PRIMARY KEY,
    store_name text NOT NULL,
    region_id  smallint NOT NULL REFERENCES {schema}.dim_region
);

CREATE TABLE {schema}.dim_category (         -- категория товара
    category_id   smallint PRIMARY KEY,
    category_name text NOT NULL
);

CREATE TABLE {schema}.fact_sales_monthly (   -- месяц × магазин × категория
    month_start date NOT NULL,
    store_id    smallint NOT NULL,
    category_id smallint NOT NULL,
    revenue     numeric(14, 2) NOT NULL,     -- выручка, ₽
    checks      integer NOT NULL             -- число чеков
);
