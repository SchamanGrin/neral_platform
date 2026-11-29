-- DDL датасета «Ауревия» (Neral demo). {schema} подставляется генератором (aurevia_raw_staging → aurevia_raw).
-- Индексы и внешние ключи создаются после загрузки: см. sql/constraints.sql.

DROP SCHEMA IF EXISTS {schema} CASCADE;
CREATE SCHEMA {schema};

CREATE TABLE {schema}.dim_sku (
    sku_id       text PRIMARY KEY,
    sku_name     text NOT NULL,
    brand        text NOT NULL,
    category     text NOT NULL,
    subcategory  text NOT NULL
);

CREATE TABLE {schema}.dim_channel (
    channel_id   smallint PRIMARY KEY,
    channel_name text NOT NULL
);

CREATE TABLE {schema}.dim_retailer (
    retailer_id   smallint PRIMARY KEY,
    retailer_name text NOT NULL,
    channel_id    smallint NOT NULL
);

CREATE TABLE {schema}.dim_geography (
    city_id          smallint PRIMARY KEY,
    city_name        text NOT NULL,
    subject_name     text NOT NULL,
    federal_district text NOT NULL,
    population       integer NOT NULL
);

CREATE TABLE {schema}.dim_outlet (
    outlet_id   integer PRIMARY KEY,
    outlet_name text NOT NULL,
    retailer_id smallint NOT NULL,
    city_id     smallint NOT NULL,
    address     text NOT NULL,
    latitude    numeric(9,6) NOT NULL,
    longitude   numeric(9,6) NOT NULL
);

CREATE TABLE {schema}.dim_commercial_unit (
    commercial_unit_id        integer PRIMARY KEY,
    parent_commercial_unit_id integer,
    level                     smallint NOT NULL,
    level_name                text NOT NULL,
    unit_name                 text NOT NULL,
    manager_name              text NOT NULL,
    manager_position          text NOT NULL
);

CREATE TABLE {schema}.bridge_outlet_commercial_unit (
    outlet_id          integer PRIMARY KEY,
    commercial_unit_id integer NOT NULL
);

CREATE UNLOGGED TABLE {schema}.fact_brand_sales_monthly (
    month_start     date NOT NULL,
    outlet_id       integer NOT NULL,
    sku_id          text NOT NULL,
    brand_units     integer NOT NULL,
    brand_sales_rub numeric(14,2) NOT NULL
);

CREATE UNLOGGED TABLE {schema}.fact_market_monthly (
    month_start      date NOT NULL,
    outlet_id        integer NOT NULL,
    category         text NOT NULL,
    market_units     integer NOT NULL,
    market_sales_rub numeric(16,2) NOT NULL
);

CREATE TABLE {schema}.scenario_registry (
    scenario_id   text PRIMARY KEY,
    scenario_name text NOT NULL,
    dashboard     text NOT NULL,
    scope         jsonb NOT NULL,
    period        text NOT NULL,
    expected      jsonb NOT NULL,
    actual        jsonb NOT NULL,
    passed        boolean NOT NULL
);

CREATE TABLE {schema}.validation_report (
    check_id   text PRIMARY KEY,
    check_name text NOT NULL,
    expected   text NOT NULL,
    actual     text NOT NULL,
    passed     boolean NOT NULL,
    details    text
);

CREATE TABLE {schema}.metadata (
    key   text PRIMARY KEY,
    value jsonb NOT NULL
);
