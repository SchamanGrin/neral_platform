-- Первичные ключи фактов, индексы и внешние ключи — после загрузки через COPY.
ALTER TABLE {schema}.fact_brand_sales_monthly SET LOGGED;
ALTER TABLE {schema}.fact_market_monthly SET LOGGED;

ALTER TABLE {schema}.fact_brand_sales_monthly ADD PRIMARY KEY (month_start, outlet_id, sku_id);
ALTER TABLE {schema}.fact_market_monthly ADD PRIMARY KEY (month_start, outlet_id, category);

CREATE INDEX ON {schema}.fact_brand_sales_monthly (outlet_id);
CREATE INDEX ON {schema}.fact_brand_sales_monthly (sku_id, month_start);
CREATE INDEX ON {schema}.fact_market_monthly (outlet_id);
CREATE INDEX ON {schema}.fact_market_monthly (category, month_start);

ALTER TABLE {schema}.dim_retailer ADD FOREIGN KEY (channel_id) REFERENCES {schema}.dim_channel;
ALTER TABLE {schema}.dim_outlet ADD FOREIGN KEY (retailer_id) REFERENCES {schema}.dim_retailer;
ALTER TABLE {schema}.dim_outlet ADD FOREIGN KEY (city_id) REFERENCES {schema}.dim_geography;
ALTER TABLE {schema}.dim_commercial_unit ADD FOREIGN KEY (parent_commercial_unit_id) REFERENCES {schema}.dim_commercial_unit;
ALTER TABLE {schema}.bridge_outlet_commercial_unit ADD FOREIGN KEY (outlet_id) REFERENCES {schema}.dim_outlet;
ALTER TABLE {schema}.bridge_outlet_commercial_unit ADD FOREIGN KEY (commercial_unit_id) REFERENCES {schema}.dim_commercial_unit;
ALTER TABLE {schema}.fact_brand_sales_monthly ADD FOREIGN KEY (outlet_id) REFERENCES {schema}.dim_outlet;
ALTER TABLE {schema}.fact_brand_sales_monthly ADD FOREIGN KEY (sku_id) REFERENCES {schema}.dim_sku;
ALTER TABLE {schema}.fact_market_monthly ADD FOREIGN KEY (outlet_id) REFERENCES {schema}.dim_outlet;

ANALYZE {schema}.fact_brand_sales_monthly;
ANALYZE {schema}.fact_market_monthly;
