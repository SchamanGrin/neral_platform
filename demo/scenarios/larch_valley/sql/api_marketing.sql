-- Функции маркетингового дашборда Larch Valley (scenario.yaml → api). Период [from, to] — по дате обращения;
-- выручка гостей канала — все оплаты гостя от обращения до to, по всем направлениям и юрлицам. Бюджет фильтром B2C/B2B
-- не делится (NULL), фильтром направления — только кампании этого направления.

-- обращения периода с фильтрами и их выручка
CREATE OR REPLACE FUNCTION {mart}._contacts(a date, b date, bx text, intr text)
RETURNS TABLE (contact_id integer, d date, kind text, channel_key text, campaign text, b2x text, interest text,
               missed boolean, called_back boolean, lead boolean, paid boolean, revenue numeric)
LANGUAGE sql STABLE AS $$
    SELECT c.contact_id, c.d, c.kind, c.channel_key, c.campaign, c.b2x, c.interest, c.missed, c.called_back, c.lead,
           c.guest_id IS NOT NULL AND c.paid_date <= b,
           coalesce((SELECT sum(gr.amount) FROM {mart}.guest_revenue gr
                     WHERE gr.guest_id = c.guest_id AND gr.d BETWEEN c.d AND b), 0)
    FROM {mart}.contact c
    WHERE c.d BETWEEN a AND b AND (bx IS NULL OR c.b2x = bx) AND (intr IS NULL OR c.interest = intr)
$$;

CREATE OR REPLACE FUNCTION {mart}._budget(a date, b date, bx text, intr text)
RETURNS TABLE (channel text, campaign text, clicks integer, cost numeric)
LANGUAGE sql STABLE AS $$
    SELECT ac.channel, ac.campaign, sum(ac.clicks)::int, sum(ac.cost)
    FROM {mart}.ad_cost ac LEFT JOIN {mart}.campaign cp USING (campaign)
    WHERE ac.d BETWEEN a AND b AND bx IS NULL AND (intr IS NULL OR cp.interest = intr)
    GROUP BY ac.channel, ac.campaign
$$;

CREATE OR REPLACE FUNCTION {mart}._mkt_params(p jsonb, fn text, OUT a date, OUT b date, OUT bx text, OUT intr text)
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
BEGIN
    a := {mart}._date(p, 'from', fn);
    b := {mart}._date(p, 'to', fn);
    IF a IS NULL OR b IS NULL OR a > b THEN
        RAISE EXCEPTION '%: from и to обязательны, from ≤ to', fn USING ERRCODE = 'invalid_parameter_value';
    END IF;
    bx := nullif({mart}._enum(coalesce(p ->> 'b2x', 'all'), ARRAY['all', 'b2c', 'b2b'], 'b2x', fn), 'all');
    intr := {mart}._enum(p ->> 'interest', ARRAY['golf', 'golf_academy', 'leisure', 'fnb', 'houses', 'events'],
                         'interest', fn);
END $fn$;

-- ---------------------------------------------------------------- mkt_overview
CREATE OR REPLACE FUNCTION {mart}.mkt_overview(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE a date; b date; bx text; intr text;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['from', 'to', 'b2x', 'interest'], 'mkt_overview');
    SELECT * INTO a, b, bx, intr FROM {mart}._mkt_params(p, 'mkt_overview');
    RETURN (
    WITH c AS (SELECT * FROM {mart}._contacts(a, b, bx, intr)),
    bud AS (SELECT channel, sum(cost) AS cost FROM {mart}._budget(a, b, bx, intr) GROUP BY channel),
    ch AS (
        SELECT c.channel_key AS channel, count(*) AS contacts, count(*) FILTER (WHERE lead) AS leads,
               count(*) FILTER (WHERE paid) AS paid, sum(revenue) AS revenue
        FROM c GROUP BY c.channel_key),
    rows AS (
        SELECT coalesce(ch.channel, bud.channel) AS channel, coalesce(ch.contacts, 0) AS contacts,
               coalesce(ch.leads, 0) AS leads, coalesce(ch.paid, 0) AS paid, coalesce(ch.revenue, 0) AS revenue,
               bud.cost AS budget
        FROM ch FULL JOIN bud ON bud.channel = ch.channel),
    t AS (SELECT sum(contacts) AS contacts, sum(leads) AS leads, sum(paid) AS paid, sum(revenue) AS revenue,
                 sum(budget) AS budget,
                 sum(revenue) FILTER (WHERE channel <> 'unknown') AS known_rev,
                 sum(contacts) FILTER (WHERE channel <> 'unknown') AS known_contacts FROM rows),
    calls AS (SELECT * FROM c WHERE kind = 'call'),
    b2b AS (SELECT * FROM {mart}._contacts(a, b, 'b2b', intr)),
    b2c AS (SELECT * FROM {mart}._contacts(a, b, 'b2c', intr))
    SELECT jsonb_build_object(
        'from', a, 'to', b, 'b2x', coalesce(bx, 'all'), 'interest', intr,
        'kpi', jsonb_build_object(
            'contacts', t.contacts,
            'contacts_yoy', {mart}._pct(t.contacts, (SELECT count(*) FROM {mart}._contacts(a - 364, b - 364, bx, intr))),
            'known_pct', round(t.known_contacts * 100.0 / nullif(t.contacts, 0), 1), 'known_target', 90,
            'budget', t.budget, 'cost_per_contact', round(t.budget / nullif(t.contacts, 0)),
            'revenue', t.revenue, 'revenue_per_rub', round(t.revenue / nullif(t.budget, 0), 1),
            'missed_pct', (SELECT round(avg(missed::int) * 100, 1) FROM calls),
            'missed_weekend_pct', (SELECT round(avg(missed::int) * 100, 1) FROM calls WHERE extract(isodow FROM d) >= 6),
            'missed', (SELECT count(*) FILTER (WHERE missed) FROM calls),
            'missed_no_callback', (SELECT count(*) FILTER (WHERE missed AND NOT called_back) FROM calls),
            'calls', (SELECT count(*) FROM calls)),
        'channels', (SELECT jsonb_agg(jsonb_build_object(
                         'channel', r.channel, 'name', coalesce(chn.name, 'Источник не определён'),
                         'budget', r.budget, 'contacts', r.contacts, 'leads', r.leads, 'paid', r.paid, 'revenue', r.revenue,
                         'cost_per_contact', round(r.budget / nullif(r.contacts, 0)),
                         'revenue_per_rub', round(r.revenue / nullif(r.budget, 0), 1),
                         'budget_share', round(r.budget * 100 / nullif(t.budget, 0), 1),
                         'revenue_share', CASE WHEN r.channel <> 'unknown'
                                               THEN round(r.revenue * 100 / nullif(t.known_rev, 0), 1) END,
                         'contacts_share', round(r.contacts * 100.0 / nullif(t.contacts, 0), 1))
                     ORDER BY r.channel = 'unknown', r.revenue DESC)
                     FROM rows r LEFT JOIN {mart}.channel chn USING (channel)),
        'missed_by_dow', (SELECT jsonb_agg(jsonb_build_object('dow', w, 'pct',
                              (SELECT round(avg(missed::int) * 100, 1) FROM calls WHERE extract(isodow FROM d) = w)) ORDER BY w)
                          FROM generate_series(1, 7) w),
        'b2b', jsonb_build_object(
            'contacts', (SELECT count(*) FROM b2b), 'leads', (SELECT count(*) FILTER (WHERE lead) FROM b2b),
            'deals', (SELECT count(*) FILTER (WHERE paid) FROM b2b), 'revenue', (SELECT sum(revenue) FROM b2b),
            'avg_deal', (SELECT round(sum(revenue) / nullif(count(*) FILTER (WHERE paid), 0)) FROM b2b),
            'avg_b2c', (SELECT round(sum(revenue) / nullif(count(*) FILTER (WHERE paid), 0)) FROM b2c),
            'sources', (SELECT jsonb_agg(jsonb_build_object('channel', channel_key, 'deals', n) ORDER BY n DESC)
                        FROM (SELECT channel_key, count(*) AS n FROM b2b WHERE paid GROUP BY channel_key) z)),
        'total', jsonb_build_object('budget', t.budget, 'contacts', t.contacts, 'leads', t.leads, 'paid', t.paid,
                                    'revenue', t.revenue, 'cost_per_contact', round(t.budget / nullif(t.contacts, 0)),
                                    'revenue_per_rub', round(t.revenue / nullif(t.budget, 0), 1)))
    FROM t);
END $fn$;

-- ---------------------------------------------------------------- mkt_channel: канал → кампании
CREATE OR REPLACE FUNCTION {mart}.mkt_channel(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE a date; b date; bx text; intr text; chn text;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['from', 'to', 'channel', 'b2x', 'interest'], 'mkt_channel');
    SELECT * INTO a, b, bx, intr FROM {mart}._mkt_params(p, 'mkt_channel');
    chn := {mart}._enum(p ->> 'channel', (SELECT array_agg(channel) || 'unknown'::text FROM {mart}.channel), 'channel', 'mkt_channel');
    IF chn IS NULL THEN
        RAISE EXCEPTION 'mkt_channel: channel обязателен' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN (
    WITH c AS (SELECT * FROM {mart}._contacts(a, b, bx, intr)),
    bud AS (SELECT * FROM {mart}._budget(a, b, bx, intr)),
    cc AS (SELECT * FROM c WHERE channel_key = chn),
    t AS (SELECT (SELECT sum(cost) FROM bud) AS budget, (SELECT count(*) FROM c) AS contacts,
                 (SELECT sum(revenue) FROM c) AS revenue),
    k AS (SELECT (SELECT sum(cost) FROM bud WHERE channel = chn) AS budget, count(*) AS contacts,
                 count(*) FILTER (WHERE lead) AS leads, count(*) FILTER (WHERE paid) AS paid, sum(revenue) AS revenue
          FROM cc),
    buys AS (   -- выручка гостей кампании по направлениям
        SELECT c2.campaign, gr.direction, sum(gr.amount) AS amount
        FROM {mart}.contact c2 JOIN {mart}.guest_revenue gr ON gr.guest_id = c2.guest_id AND gr.d BETWEEN c2.d AND b
        WHERE c2.contact_id IN (SELECT contact_id FROM cc) GROUP BY c2.campaign, gr.direction),
    camps AS (
        SELECT cp.campaign, cp.name, cp.interest,
               (SELECT sum(cost) FROM bud WHERE bud.campaign = cp.campaign) AS budget,
               (SELECT sum(clicks) FROM bud WHERE bud.campaign = cp.campaign) AS clicks,
               count(cc.contact_id) AS contacts, count(*) FILTER (WHERE cc.lead) AS leads,
               count(*) FILTER (WHERE cc.paid) AS paid, coalesce(sum(cc.revenue), 0) AS revenue
        FROM {mart}.campaign cp LEFT JOIN cc ON cc.campaign = cp.campaign
        WHERE cp.channel = chn AND (intr IS NULL OR cp.interest = intr)
        GROUP BY cp.campaign, cp.name, cp.interest)
    SELECT jsonb_build_object(
        'from', a, 'to', b, 'channel', chn,
        'name', coalesce((SELECT name FROM {mart}.channel WHERE channel = chn), 'Источник не определён'),
        'kpi', jsonb_build_object(
            'budget', k.budget, 'budget_share', round(k.budget * 100 / nullif(t.budget, 0), 1),
            'contacts', k.contacts, 'contacts_share', round(k.contacts * 100.0 / nullif(t.contacts, 0), 1),
            'cost_per_contact', round(k.budget / nullif(k.contacts, 0)),
            'paid', k.paid, 'paid_pct', round(k.paid * 100.0 / nullif(k.contacts, 0), 1),
            'revenue', k.revenue, 'revenue_per_rub', round(k.revenue / nullif(k.budget, 0), 1),
            'resort_revenue_per_rub', round(t.revenue / nullif(t.budget, 0), 1)),
        'campaigns', coalesce((SELECT jsonb_agg(jsonb_build_object(
                          'campaign', campaign, 'name', name, 'interest', interest, 'budget', budget, 'clicks', clicks,
                          'contacts', contacts, 'leads', leads, 'paid', paid, 'revenue', revenue,
                          'revenue_per_rub', round(revenue / nullif(budget, 0), 1),
                          'budget_share', round(budget * 100 / nullif(t.budget, 0), 1),
                          'buys', (SELECT jsonb_agg(jsonb_build_object('direction', direction, 'amount', amount)
                                                    ORDER BY amount DESC) FROM buys WHERE buys.campaign = camps.campaign))
                      ORDER BY budget DESC NULLS LAST) FROM camps WHERE budget > 0 OR contacts > 0), '[]'::jsonb),
        'buys', (SELECT jsonb_agg(jsonb_build_object('direction', direction, 'amount', amount) ORDER BY amount DESC)
                 FROM (SELECT direction, sum(amount) AS amount FROM buys GROUP BY direction) z))
    FROM k, t);
END $fn$;
