-- Витрины Larch Valley в {mart} из сырого слоя {raw}. Аддитивные агрегаты (выручка, чеки, бюджет, обращения)
-- лежат на грейне «день × срез фильтров»; неаддитивные (гости, загрузка, рейтинг) — на своём грейне. Функции страницы —
-- sql/functions.sql и sql/api.sql; рейтинг и лента сигналов — hooks.build_marts (signals.py).

CREATE SCHEMA {mart};

-- ---------------------------------------------------------------- справочники
CREATE TABLE {mart}.direction AS SELECT direction, name, legal FROM {raw}.dim_direction;
CREATE TABLE {mart}.object AS SELECT * FROM {raw}.dim_object;
CREATE TABLE {mart}.item AS
SELECT i.item_id, i.item, i.name, i.kind, i.object, o.direction
FROM {raw}.dim_item i JOIN {raw}.dim_object o USING (object);
CREATE TABLE {mart}.cal AS SELECT * FROM {raw}.dim_date;
CREATE TABLE {mart}.forecast AS SELECT * FROM {raw}.dim_forecast;
CREATE TABLE {mart}.channel AS SELECT * FROM {raw}.dim_channel;
CREATE TABLE {mart}.campaign AS SELECT * FROM {raw}.dim_campaign;
CREATE TABLE {mart}.event AS SELECT * FROM {raw}.dim_event;

-- период данных: последний день продаж — «вчера» самой поздней даты отчёта
CREATE TABLE {mart}.meta (key text PRIMARY KEY, value jsonb NOT NULL);
INSERT INTO {mart}.meta
SELECT 'period', jsonb_build_object('min', min(d), 'max', max(d)) FROM {raw}.fact_sale;

-- ---------------------------------------------------------------- выручка
-- день × позиция × сегмент × формат гостя визита (аддитивно)
CREATE TABLE {mart}.sale_day AS
SELECT s.d, s.item_id, i.object, i.direction, i.kind, v.segment, v.format,
       sum(s.amount) AS amount, sum(s.qty)::int AS qty, count(*)::int AS lines,
       count(s.guest_id)::int AS linked
FROM {raw}.fact_sale s
JOIN {mart}.item i USING (item_id)
JOIN {raw}.fact_visit v USING (visit_id)
GROUP BY s.d, s.item_id, i.object, i.direction, i.kind, v.segment, v.format;
CREATE INDEX ON {mart}.sale_day (d, direction);
CREATE INDEX ON {mart}.sale_day (object, d);

-- план (Excel): день × направление
CREATE TABLE {mart}.plan_day AS SELECT d, direction, amount FROM {raw}.fact_plan;
CREATE INDEX ON {mart}.plan_day (d);

-- ---------------------------------------------------------------- гости (не аддитивны по направлениям)
-- активность визита: направление и объект по продажам, сессиям и стартам
CREATE TABLE {mart}.visit_activity AS
SELECT DISTINCT s.visit_id, s.d, i.direction, i.object
FROM {raw}.fact_sale s JOIN {mart}.item i USING (item_id)
UNION
SELECT visit_id, d, 'leisure', object FROM {raw}.fact_session
UNION
SELECT visit_id, d, 'golf', 'course' FROM {raw}.fact_start;

-- день × срез (all | направление | объект) × сегмент × формат → гости
CREATE TABLE {mart}.guest_day AS
SELECT v.d, 'all'::text AS scope, v.segment, v.format, count(*)::int AS guests
FROM {raw}.fact_visit v GROUP BY v.d, v.segment, v.format
UNION ALL
SELECT a.d, 'dir:' || a.direction, v.segment, v.format, count(DISTINCT a.visit_id)::int
FROM {mart}.visit_activity a JOIN {raw}.fact_visit v USING (visit_id)
GROUP BY a.d, a.direction, v.segment, v.format
UNION ALL
SELECT a.d, 'obj:' || a.object, v.segment, v.format, count(DISTINCT a.visit_id)::int
FROM {mart}.visit_activity a JOIN {raw}.fact_visit v USING (visit_id)
GROUP BY a.d, a.object, v.segment, v.format;
CREATE INDEX ON {mart}.guest_day (d, scope);

-- ---------------------------------------------------------------- загрузка
-- люди одновременно на объекте на середине часа (бассейн, каток, трассы)
CREATE TABLE {mart}.occupancy_hour AS
SELECT s.d, s.object, h.hour::smallint AS hour, count(*)::int AS people
FROM {raw}.fact_session s
CROSS JOIN generate_series(0, 23) h(hour)
WHERE s.t_in <= h.hour + 0.5 AND s.t_out > h.hour + 0.5
GROUP BY s.d, s.object, h.hour;
CREATE INDEX ON {mart}.occupancy_hour (object, d);

-- старты на поле по часам
CREATE TABLE {mart}.starts_hour AS
SELECT d, hour, count(*)::int AS starts, count(*) FILTER (WHERE is_member)::int AS member_starts
FROM {raw}.fact_start GROUP BY d, hour;

-- ночи гостевых домов с датой брони (занятость на дату отчёта — брони, созданные до неё)
CREATE TABLE {mart}.house_night AS
SELECT (b.d_from + k)::date AS d, b.house_no, b.booking_id, b.created, b.travel, b.price_night
FROM {raw}.fact_booking b
CROSS JOIN LATERAL generate_series(0, b.d_to - b.d_from - 1) k;
CREATE INDEX ON {mart}.house_night (d);

-- ---------------------------------------------------------------- события, членства, академия, отзывы
CREATE TABLE {mart}.registration AS SELECT * FROM {raw}.fact_registration;
CREATE TABLE {mart}.membership AS SELECT * FROM {raw}.fact_membership;
CREATE TABLE {mart}.trial AS SELECT * FROM {raw}.fact_trial;
CREATE TABLE {mart}.review AS SELECT * FROM {raw}.fact_review;
CREATE INDEX ON {mart}.review (object, d);

-- ---------------------------------------------------------------- маркетинг
CREATE TABLE {mart}.contact AS
SELECT c.*, coalesce(c.channel, 'unknown') AS channel_key FROM {raw}.fact_contact c;
CREATE INDEX ON {mart}.contact (d);

CREATE TABLE {mart}.ad_cost AS
SELECT d, channel, campaign, sum(clicks)::int AS clicks, sum(cost) AS cost
FROM {raw}.fact_ad_cost GROUP BY d, channel, campaign;
CREATE INDEX ON {mart}.ad_cost (d);

-- выручка идентифицированного гостя: гость × день × направление (для выручки каналов и гостя за сезон)
CREATE TABLE {mart}.guest_revenue AS
SELECT s.guest_id, s.d, i.direction, sum(s.amount) AS amount
FROM {raw}.fact_sale s JOIN {mart}.item i USING (item_id)
WHERE s.guest_id IS NOT NULL
GROUP BY s.guest_id, s.d, i.direction;
CREATE INDEX ON {mart}.guest_revenue (guest_id, d);
CREATE INDEX ON {mart}.guest_revenue (d);

CREATE TABLE {mart}.guest AS SELECT * FROM {raw}.dim_guest;

CREATE TABLE {mart}.deal AS SELECT * FROM {raw}.fact_deal;

ANALYZE {mart}.sale_day; ANALYZE {mart}.guest_day; ANALYZE {mart}.guest_revenue; ANALYZE {mart}.occupancy_hour;
