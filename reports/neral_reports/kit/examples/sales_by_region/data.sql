-- Данные образца sales_by_region: выручка по месяцам, регионам и каналам двух арендаторов.
CREATE SCHEMA IF NOT EXISTS ex_regions;
CREATE TABLE ex_regions.sales (period text, tenant text, region text, channel text, revenue numeric, orders integer);
INSERT INTO ex_regions.sales VALUES
  ('2026-02','t1','Север','онлайн',120000,240), ('2026-02','t1','Север','магазин',80000,200),
  ('2026-02','t1','Юг','онлайн',60000,130),     ('2026-02','t1','Юг','магазин',90000,210),
  ('2026-02','t1','Запад','онлайн',40000,90),   ('2026-02','t1','Запад','магазин',30000,70),
  ('2026-03','t1','Север','онлайн',150000,290), ('2026-03','t1','Север','магазин',82000,205),
  ('2026-03','t1','Юг','онлайн',58000,125),     ('2026-03','t1','Юг','магазин',84000,195),
  ('2026-03','t1','Запад','онлайн',47000,100),  ('2026-03','t1','Запад','магазин',31000,72),
  ('2026-02','t2','Север','онлайн',500000,900), ('2026-03','t2','Север','онлайн',450000,820);
-- Область ключа автора: сервис ставит reports.scope = {"scope_tenant": …}; роль источника видит только свои строки.
ALTER TABLE ex_regions.sales ENABLE ROW LEVEL SECURITY;
CREATE POLICY by_scope ON ex_regions.sales
  USING (tenant = nullif(current_setting('reports.scope', true), '')::jsonb ->> 'scope_tenant');
