-- Данные образца avg_check_mix: выручка и заказы по месяцам и каналам двух арендаторов.
CREATE SCHEMA IF NOT EXISTS ex_check;
CREATE TABLE ex_check.orders (period text, tenant text, channel text, revenue numeric, orders integer);
INSERT INTO ex_check.orders VALUES
  ('2026-02','t1','приложение',300000,1000), ('2026-02','t1','сайт',200000,1000), ('2026-02','t1','магазин',150000,1500),
  ('2026-03','t1','приложение',390000,1250), ('2026-03','t1','сайт',190000,950),  ('2026-03','t1','магазин',140000,1450),
  ('2026-02','t2','сайт',900000,3000),       ('2026-03','t2','сайт',800000,2900);
-- Область ключа автора: сервис ставит reports.scope = {"scope_tenant": …}; роль источника видит только свои строки.
ALTER TABLE ex_check.orders ENABLE ROW LEVEL SECURITY;
CREATE POLICY by_scope ON ex_check.orders
  USING (tenant = nullif(current_setting('reports.scope', true), '')::jsonb ->> 'scope_tenant');
