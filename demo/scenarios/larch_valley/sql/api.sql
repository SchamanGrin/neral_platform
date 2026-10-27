-- Функции страницы Larch Valley (scenario.yaml → api): <имя>(p jsonb) RETURNS jsonb, ручка /api/larch-valley/fn/<имя>.
-- Числа без форматирования: деньги — рубли, доли и темпы — %, страница форматирует сама. «Вчера» y = дата отчёта − 1;
-- «год назад» — те же дни недели (−364). Неверный параметр — invalid_parameter_value (422).

-- ---------------------------------------------------------------- meta: справочники страницы
CREATE OR REPLACE FUNCTION {mart}.meta(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
BEGIN
    PERFORM {mart}._keys(p, ARRAY[]::text[], 'meta');
    RETURN jsonb_build_object(
        'period', (SELECT value FROM {mart}.meta WHERE key = 'period'),
        'seasons', (SELECT value FROM {mart}.meta WHERE key = 'seasons'),
        'directions', (SELECT jsonb_agg(jsonb_build_object('direction', direction, 'name', name) ORDER BY direction)
                       FROM {mart}.direction),
        'objects', (SELECT jsonb_agg(jsonb_build_object('object', object, 'name', name, 'direction', direction,
                                                        'open', jsonb_build_array(open_from, open_to),
                                                        'capacity', capacity, 'unit', unit) ORDER BY object)
                    FROM {mart}.object),
        'channels', (SELECT jsonb_agg(jsonb_build_object('channel', channel, 'name', name) ORDER BY channel)
                     FROM {mart}.channel),
        'campaigns', (SELECT jsonb_agg(jsonb_build_object('campaign', campaign, 'channel', channel, 'name', name,
                                                          'interest', interest) ORDER BY campaign)
                      FROM {mart}.campaign));
END $fn$;

-- ---------------------------------------------------------------- выручка: общие куски
-- выручка направлений по дням периода с фильтром гостя
CREATE OR REPLACE FUNCTION {mart}._rev(a date, b date, seg text, fmt text)
RETURNS TABLE (d date, direction text, object text, kind text, item_id smallint, amount numeric, qty integer,
               lines integer, linked integer)
LANGUAGE sql STABLE AS $$
    SELECT d, direction, object, kind, item_id, sum(amount), sum(qty)::int, sum(lines)::int, sum(linked)::int
    FROM {mart}.sale_day
    WHERE d BETWEEN a AND b AND (seg IS NULL OR segment = seg) AND (fmt IS NULL OR format = fmt)
    GROUP BY d, direction, object, kind, item_id
$$;

CREATE OR REPLACE FUNCTION {mart}._guests(a date, b date, p_scope text, seg text, fmt text) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT coalesce(sum(guests), 0)::int FROM {mart}.guest_day
    WHERE d BETWEEN a AND b AND scope = p_scope AND (seg IS NULL OR segment = seg) AND (fmt IS NULL OR format = fmt)
$$;

CREATE OR REPLACE FUNCTION {mart}._pct(cur numeric, base numeric) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$ SELECT round((cur / nullif(base, 0) - 1) * 100, 1) $$;

-- пик одновременно за день и его час
CREATE OR REPLACE FUNCTION {mart}._peak(p_object text, d date) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object('people', o.people, 'hour', o.hour, 'capacity', ob.capacity,
                              'pct', round(o.people * 100.0 / nullif(ob.capacity, 0), 1))
    FROM {mart}.occupancy_hour o JOIN {mart}.object ob USING (object)
    WHERE o.object = p_object AND o.d = $2 ORDER BY o.people DESC, o.hour LIMIT 1
$$;

-- главная метрика плитки направления на день y (числа; подписи — страница)
CREATE OR REPLACE FUNCTION {mart}._dir_metric(p_dir text, y date, seg text, fmt text) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE r jsonb;
BEGIN
    IF p_dir = 'golf' THEN
        SELECT jsonb_build_object('starts', coalesce(sum(starts), 0), 'member_starts', coalesce(sum(member_starts), 0),
                                  'load_pct', round(coalesce(sum(starts), 0) * 100.0 /
                                                    (SELECT capacity FROM {mart}.object WHERE object = 'course'), 1),
                                  'open', {mart}.is_open('course', y),
                                  'renewals', (SELECT count(*) FROM {mart}.membership m
                                               WHERE m.is_renewal AND m.paid = y))
        INTO r FROM {mart}.starts_hour WHERE d = y;
    ELSIF p_dir = 'leisure' THEN
        SELECT jsonb_agg(jsonb_build_object('object', o.object, 'name', o.name,
                                            'visits', {mart}._guests(y, y, 'obj:' || o.object, seg, fmt),
                                            'peak', {mart}._peak(o.object, y)) ORDER BY o.object)
        INTO r FROM {mart}.object o
        WHERE o.direction = 'leisure' AND {mart}.is_open(o.object, y);
        r := jsonb_build_object('objects', coalesce(r, '[]'::jsonb));
    ELSIF p_dir = 'fnb' THEN
        WITH c AS (SELECT * FROM {mart}._rev(y, y, seg, fmt) WHERE direction = 'fnb'),
             l AS (SELECT * FROM {mart}._rev(y - 364, y - 364, seg, fmt) WHERE direction = 'fnb')
        SELECT jsonb_build_object('checks', (SELECT coalesce(sum(lines), 0) FROM c),
                                  'avg_check', (SELECT round(sum(amount) / nullif(sum(lines), 0)) FROM c),
                                  'avg_check_yoy', {mart}._pct((SELECT sum(amount) / nullif(sum(lines), 0) FROM c),
                                                               (SELECT sum(amount) / nullif(sum(lines), 0) FROM l)),
                                  'top_object', (SELECT o.name FROM c JOIN {mart}.object o USING (object)
                                                 GROUP BY o.name ORDER BY sum(c.amount) DESC LIMIT 1),
                                  'top_share', (SELECT round(max(x) * 100.0 / nullif(sum(x), 0)) FROM
                                                (SELECT sum(amount) x FROM c GROUP BY object) z))
        INTO r;
    ELSIF p_dir = 'houses' THEN
        SELECT jsonb_build_object('occupied', count(DISTINCT house_no), 'houses',
                                  (SELECT capacity FROM {mart}.object WHERE object = 'houses'),
                                  'avg_night', round(avg(price_night)))
        INTO r FROM {mart}.house_night WHERE d = y;
    ELSIF p_dir = 'events' THEN
        SELECT jsonb_build_object(
            'events', (SELECT jsonb_agg(jsonb_build_object('name', name, 'kind', kind, 'players', players))
                       FROM {mart}.event WHERE d = y AND kind IN ('private', 'corporate', 'own')),
            'open_deals', count(*), 'open_value', coalesce(sum(value), 0))
        INTO r FROM {mart}.deal
        WHERE created <= y AND (status = 'won' AND event_date > y OR status = 'lost' AND closed > y);
    END IF;
    RETURN r;
END $fn$;

-- ---------------------------------------------------------------- rev_overview: обзор утреннего отчёта
CREATE OR REPLACE FUNCTION {mart}.rev_overview(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE
    dt date;
    y date;
    s0 date;
    seg text;
    fmt text;
    filtered boolean;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['date', 'segment', 'format'], 'rev_overview');
    dt := {mart}._date(p, 'date', 'rev_overview');
    IF dt IS NULL THEN
        RAISE EXCEPTION 'rev_overview: date обязателен' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    seg := {mart}._enum(p ->> 'segment', ARRAY['member', 'resident', 'guest'], 'segment', 'rev_overview');
    fmt := {mart}._enum(p ->> 'format', ARRAY['family', 'couple', 'solo', 'corporate'], 'format', 'rev_overview');
    filtered := seg IS NOT NULL OR fmt IS NOT NULL;
    y := dt - 1;
    s0 := {mart}.season_start(y);
    RETURN (
    WITH r AS (SELECT * FROM {mart}._rev(least(s0, y - 13) - 364, y, seg, fmt)),
    dirs AS (SELECT direction, name FROM {mart}.direction),
    day_dir AS (SELECT d, direction, sum(amount) AS amount FROM r GROUP BY d, direction),
    tot AS (
        SELECT sum(amount) FILTER (WHERE d = y) AS y_rev,
               sum(amount) FILTER (WHERE d = y - 364) AS ly_rev,
               sum(amount) FILTER (WHERE d BETWEEN y - 6 AND y) AS w_rev,
               sum(amount) FILTER (WHERE d BETWEEN y - 370 AND y - 364) AS lw_rev,
               sum(amount) FILTER (WHERE d BETWEEN s0 AND y) AS s_rev,
               sum(amount) FILTER (WHERE d BETWEEN s0 - 364 AND y - 364) AS ls_rev
        FROM day_dir),
    pl AS (
        SELECT sum(amount) FILTER (WHERE d = y) AS y_plan, sum(amount) FILTER (WHERE d BETWEEN s0 AND y) AS s_plan
        FROM {mart}.plan_day WHERE d BETWEEN s0 AND y AND NOT filtered),
    share AS (SELECT direction, sum(amount) FILTER (WHERE d BETWEEN s0 AND y) AS s_rev FROM day_dir GROUP BY direction),
    sig AS (SELECT DISTINCT direction FROM {mart}.signal WHERE d = dt),
    tiles AS (
        SELECT dirs.direction, dirs.name,
               coalesce((SELECT amount FROM day_dir x WHERE x.d = y AND x.direction = dirs.direction), 0) AS rev,
               (SELECT amount FROM day_dir x WHERE x.d = y - 364 AND x.direction = dirs.direction) AS ly,
               coalesce(share.s_rev, 0) AS s_rev,
               (SELECT jsonb_agg(coalesce((SELECT amount FROM day_dir x WHERE x.d = g::date AND x.direction = dirs.direction), 0)
                                 ORDER BY g)
                FROM generate_series(y - 13, y, interval '1 day') g) AS spark,
               (SELECT jsonb_agg(o.name ORDER BY o.object) FROM {mart}.object o
                WHERE o.direction = dirs.direction AND {mart}.is_open(o.object, y)) AS open_objects,
               dirs.direction IN (SELECT direction FROM sig) AS alert
        FROM dirs LEFT JOIN share USING (direction)),
    wallet AS (
        SELECT gr.direction, sum(gr.amount) FILTER (WHERE gr.d BETWEEN s0 AND y) AS cur,
               sum(gr.amount) FILTER (WHERE gr.d BETWEEN s0 - 364 AND y - 364) AS ly
        FROM {mart}.guest_revenue gr JOIN {mart}.guest g USING (guest_id)
        WHERE (gr.d BETWEEN s0 AND y OR gr.d BETWEEN s0 - 364 AND y - 364) AND (seg IS NULL OR g.segment = seg)
          AND (fmt IS NULL OR g.format = fmt)
        GROUP BY gr.direction),
    wn AS (
        SELECT count(DISTINCT gr.guest_id) FILTER (WHERE gr.d BETWEEN s0 AND y) AS cur,
               count(DISTINCT gr.guest_id) FILTER (WHERE gr.d BETWEEN s0 - 364 AND y - 364) AS ly
        FROM {mart}.guest_revenue gr JOIN {mart}.guest g USING (guest_id)
        WHERE (gr.d BETWEEN s0 AND y OR gr.d BETWEEN s0 - 364 AND y - 364) AND (seg IS NULL OR g.segment = seg)
          AND (fmt IS NULL OR g.format = fmt)),
    linked AS (SELECT sum(linked)::numeric / nullif(sum(lines), 0) AS share FROM r
               WHERE d BETWEEN s0 AND y AND direction = 'fnb')
    SELECT jsonb_build_object(
        'date', dt, 'yesterday', y, 'season_start', s0, 'season', {mart}.season_key(y), 'filtered', filtered,
        'kpi', jsonb_build_object(
            'revenue', tot.y_rev, 'revenue_yoy', {mart}._pct(tot.y_rev, tot.ly_rev),
            'revenue_plan', pl.y_plan, 'revenue_vs_plan', {mart}._pct(tot.y_rev, pl.y_plan),
            'week', tot.w_rev, 'week_yoy', {mart}._pct(tot.w_rev, tot.lw_rev),
            'season', tot.s_rev, 'season_plan', pl.s_plan,
            'season_plan_pct', round(tot.s_rev * 100 / nullif(pl.s_plan, 0), 1),
            'season_yoy', {mart}._pct(tot.s_rev, tot.ls_rev),
            'guests', {mart}._guests(y, y, 'all', seg, fmt),
            'guests_yoy', {mart}._pct({mart}._guests(y, y, 'all', seg, fmt), {mart}._guests(y - 364, y - 364, 'all', seg, fmt))),
        'tiles', (SELECT jsonb_agg(jsonb_build_object(
                      'direction', t.direction, 'name', t.name, 'revenue', t.rev, 'yoy', {mart}._pct(t.rev, t.ly),
                      'season_share', round(t.s_rev * 100 / nullif((SELECT s_rev FROM tot), 0), 1),
                      'open_objects', coalesce(t.open_objects, '[]'::jsonb), 'alert', t.alert, 'spark', t.spark,
                      'metric', {mart}._dir_metric(t.direction, y, seg, fmt))
                  ORDER BY t.s_rev DESC, t.rev DESC) FROM tiles t),
        'days', (SELECT jsonb_agg(g::date ORDER BY g) FROM generate_series(y - 13, y, interval '1 day') g),
        'daily', (SELECT jsonb_object_agg(t.direction, t.spark) FROM tiles t),
        'wallet', jsonb_build_object(
            'guests', wn.cur, 'per_guest', round((SELECT sum(cur) FROM wallet) / nullif(wn.cur, 0)),
            'per_guest_ly', round((SELECT sum(ly) FROM wallet) / nullif(wn.ly, 0)),
            'yoy', {mart}._pct((SELECT sum(cur) FROM wallet) / nullif(wn.cur, 0), (SELECT sum(ly) FROM wallet) / nullif(wn.ly, 0)),
            'by_direction', (SELECT jsonb_agg(jsonb_build_object('direction', w.direction, 'per_guest',
                                                                 round(w.cur / nullif(wn.cur, 0))) ORDER BY w.cur DESC)
                             FROM wallet w WHERE w.cur > 0),
            'fnb_linked_pct', round((SELECT share FROM linked) * 100)))
    FROM tot, pl, wn);
END $fn$;

-- ---------------------------------------------------------------- signals: лента на дату отчёта
CREATE OR REPLACE FUNCTION {mart}.signals(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE dt date; lim int;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['date', 'limit'], 'signals');
    dt := {mart}._date(p, 'date', 'signals');
    IF dt IS NULL THEN
        RAISE EXCEPTION 'signals: date обязателен' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    lim := coalesce((p ->> 'limit')::int, 5);
    RETURN jsonb_build_object('date', dt, 'items', coalesce((
        SELECT jsonb_agg(jsonb_build_object('rank', rank, 'rule', rule, 'direction', direction, 'object', object,
                                            'title', title, 'body', body, 'impact', impact, 'streak', streak)
                         ORDER BY rank)
        FROM {mart}.signal WHERE d = dt AND rank <= lim), '[]'::jsonb));
END $fn$;

-- ---------------------------------------------------------------- rev_direction: детализация направления
CREATE OR REPLACE FUNCTION {mart}.rev_direction(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE
    dt date;
    y date;
    s0 date;
    dir text;
    seg text;
    fmt text;
    main_obj text;
    cap numeric;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['date', 'direction', 'segment', 'format'], 'rev_direction');
    dt := {mart}._date(p, 'date', 'rev_direction');
    dir := {mart}._enum(p ->> 'direction', (SELECT array_agg(direction) FROM {mart}.direction), 'direction', 'rev_direction');
    IF dt IS NULL OR dir IS NULL THEN
        RAISE EXCEPTION 'rev_direction: date и direction обязательны' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    seg := {mart}._enum(p ->> 'segment', ARRAY['member', 'resident', 'guest'], 'segment', 'rev_direction');
    fmt := {mart}._enum(p ->> 'format', ARRAY['family', 'couple', 'solo', 'corporate'], 'format', 'rev_direction');
    y := dt - 1;
    s0 := {mart}.season_start(y);
    -- объект с почасовой загрузкой: поле (старты) или работающий объект отдыха с вместимостью
    main_obj := CASE WHEN dir = 'golf' THEN 'course'
                     WHEN dir = 'leisure' THEN (SELECT object FROM {mart}.object WHERE direction = 'leisure'
                                                  AND capacity IS NOT NULL AND {mart}.is_open(object, y) LIMIT 1) END;
    cap := CASE WHEN dir = 'golf' THEN 5 ELSE (SELECT capacity FROM {mart}.object WHERE object = main_obj) END;
    RETURN (
    WITH r AS (SELECT * FROM {mart}._rev(least(s0, y - 6) - 364, y, seg, fmt) WHERE direction = dir),
    k AS (SELECT kind,
                 coalesce(sum(amount) FILTER (WHERE d = y), 0) AS y_rev,
                 coalesce(sum(amount) FILTER (WHERE d BETWEEN y - 6 AND y), 0) AS w_rev,
                 coalesce(sum(amount) FILTER (WHERE d BETWEEN s0 AND y), 0) AS s_rev,
                 sum(amount) FILTER (WHERE d BETWEEN s0 - 364 AND y - 364) AS ls_rev
          FROM r GROUP BY kind),
    tot AS (SELECT sum(amount) FILTER (WHERE d = y) AS y_rev, sum(amount) FILTER (WHERE d = y - 364) AS ly_rev,
                   sum(amount) FILTER (WHERE d BETWEEN s0 AND y) AS s_rev FROM r),
    pl AS (SELECT sum(amount) AS s_plan FROM {mart}.plan_day WHERE direction = dir AND d BETWEEN s0 AND y
             AND seg IS NULL AND fmt IS NULL),
    load AS (
        SELECT g::date AS d, h AS hour,
               CASE WHEN dir = 'golf' THEN (SELECT starts FROM {mart}.starts_hour sh WHERE sh.d = g::date AND sh.hour = h)
                    ELSE (SELECT people FROM {mart}.occupancy_hour o WHERE o.object = main_obj AND o.d = g::date AND o.hour = h)
               END AS v
        FROM generate_series(y - 6, y, interval '1 day') g, generate_series(7, 21) h
        WHERE main_obj IS NOT NULL),
    ev AS (
        SELECT e.*,
               (SELECT sum(amount) FROM {mart}.sale_day sd WHERE sd.d = e.d AND sd.direction = 'fnb') AS fnb,
               (SELECT avg(x) FROM (SELECT sum(amount) x FROM {mart}.sale_day sd
                                    WHERE sd.direction = 'fnb' AND sd.d BETWEEN e.d - 28 AND e.d + 28
                                      AND extract(isodow FROM sd.d) = extract(isodow FROM e.d) AND sd.d <> e.d
                                      AND sd.d <= y AND NOT EXISTS (SELECT 1 FROM {mart}.event e2 WHERE e2.d = sd.d
                                                                     AND e2.kind IN ('tournament', 'race'))
                                    GROUP BY sd.d) z) AS fnb_base,
               (SELECT count(DISTINCT house_no) FROM {mart}.house_night hn WHERE hn.d = e.d AND hn.created <= y) AS houses,
               (SELECT count(*) FROM {mart}.registration rg WHERE rg.event_id = e.event_id AND rg.reg_date <= y) AS regs
        FROM {mart}.event e
        WHERE e.d BETWEEN s0 AND y + 14
          AND (dir = 'golf' AND e.kind = 'tournament' OR dir = 'leisure' AND e.kind = 'race'
               OR dir = 'events' AND e.kind IN ('private', 'corporate', 'own'))),
    objs AS (
        SELECT o.object, o.name, {mart}.is_open(o.object, y) AS open,
               (SELECT sum(amount) FROM r WHERE r.object = o.object AND r.d = y) AS y_rev,
               (SELECT sum(amount) FROM r WHERE r.object = o.object AND r.d = y - 364) AS ly_rev,
               {mart}._guests(y, y, 'obj:' || o.object, seg, fmt) AS visits,
               (SELECT rating FROM {mart}.rating_day rd WHERE rd.object = o.object AND rd.d = y) AS rating,
               o.capacity IS NOT NULL AND o.object NOT IN ('course', 'houses') AS has_detail
        FROM {mart}.object o WHERE o.direction = dir)
    SELECT jsonb_build_object(
        'date', dt, 'yesterday', y, 'season_start', s0, 'direction', dir,
        'name', (SELECT name FROM {mart}.direction WHERE direction = dir),
        'kpi', jsonb_build_object('revenue', tot.y_rev, 'revenue_yoy', {mart}._pct(tot.y_rev, tot.ly_rev),
                                  'season', tot.s_rev, 'season_plan', pl.s_plan,
                                  'season_plan_pct', round(tot.s_rev * 100 / nullif(pl.s_plan, 0), 1),
                                  'guests', {mart}._guests(y, y, 'dir:' || dir, seg, fmt),
                                  'metric', {mart}._dir_metric(dir, y, seg, fmt)),
        'items', (SELECT jsonb_agg(jsonb_build_object('kind', kind, 'yesterday', y_rev, 'week', w_rev, 'season', s_rev,
                                                      'season_yoy', {mart}._pct(s_rev, ls_rev)) ORDER BY s_rev DESC)
                  FROM k WHERE s_rev > 0 OR w_rev > 0),
        'load', CASE WHEN main_obj IS NULL THEN NULL ELSE jsonb_build_object(
                    'object', main_obj, 'capacity', cap, 'unit', CASE WHEN dir = 'golf' THEN 'стартов в час' ELSE 'человек' END,
                    'days', (SELECT jsonb_agg(g::date ORDER BY g) FROM generate_series(y - 6, y, interval '1 day') g),
                    'hours', (SELECT jsonb_agg(h ORDER BY h) FROM generate_series(7, 21) h),
                    'values', (SELECT jsonb_agg(row ORDER BY d) FROM (
                                 SELECT d, jsonb_agg(round(coalesce(v, 0) * 100.0 / cap) ORDER BY hour) AS row
                                 FROM load GROUP BY d) z)) END,
        'objects', (SELECT jsonb_agg(jsonb_build_object('object', object, 'name', name, 'open', open, 'revenue', y_rev,
                                                        'yoy', {mart}._pct(y_rev, ly_rev), 'visits', visits,
                                                        'rating', rating, 'detail', has_detail) ORDER BY open DESC, y_rev DESC NULLS LAST)
                    FROM objs),
        'events', (SELECT jsonb_agg(jsonb_build_object('event_id', event_id, 'name', name, 'kind', kind, 'level', level,
                                                       'date', d, 'players', CASE WHEN d > y THEN regs ELSE players END,
                                                       'upcoming', d > y, 'value', value,
                                                       'fnb_effect', CASE WHEN d <= y THEN {mart}._pct(fnb, fnb_base) END,
                                                       'houses', houses) ORDER BY d)
                   FROM ev),
        'extra', CASE WHEN dir = 'golf' THEN jsonb_build_object(
                    'academy', (WITH w AS (SELECT * FROM {mart}.trial
                                           WHERE d BETWEEN y - 41 AND y - 14 OR d BETWEEN y - 405 AND y - 378)
                                SELECT jsonb_build_object(
                                    'trials', count(*) FILTER (WHERE d >= y - 41),
                                    'converted', count(*) FILTER (WHERE d >= y - 41 AND converted IS NOT NULL),
                                    'conversion', round(avg((converted IS NOT NULL)::int) FILTER (WHERE d >= y - 41) * 100, 1),
                                    'conversion_ly', round(avg((converted IS NOT NULL)::int) FILTER (WHERE d < y - 41) * 100, 1),
                                    'trials_week', (SELECT count(*) FROM {mart}.trial t WHERE t.d BETWEEN y - 6 AND y))
                                FROM w),
                    'renewals', (SELECT jsonb_build_object(
                                     'season', CASE WHEN extract(month FROM y) >= 6 THEN extract(year FROM y)::int + 1
                                                    ELSE extract(year FROM y)::int END,
                                     'done', count(*) FILTER (WHERE is_renewal AND paid <= y AND season =
                                             CASE WHEN extract(month FROM y) >= 6 THEN extract(year FROM y)::int + 1
                                                  ELSE extract(year FROM y)::int END),
                                     'done_ly', count(*) FILTER (WHERE is_renewal AND paid <= y - 364 AND season =
                                             CASE WHEN extract(month FROM y) >= 6 THEN extract(year FROM y)::int
                                                  ELSE extract(year FROM y)::int - 1 END))
                                 FROM {mart}.membership))
                 WHEN dir = 'events' THEN _dir_metric_events.v END)
    FROM tot, pl, LATERAL (SELECT {mart}._dir_metric('events', y, seg, fmt) AS v) _dir_metric_events);
END $fn$;

-- ---------------------------------------------------------------- rev_object: детализация объекта
CREATE OR REPLACE FUNCTION {mart}.rev_object(p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET jit = off AS $fn$   -- JIT: оценка стоимости завышена, компиляция дольше запроса
DECLARE
    dt date;
    y date;
    obj text;
    seg text;
    sat date;
BEGIN
    PERFORM {mart}._keys(p, ARRAY['date', 'object', 'segment'], 'rev_object');
    dt := {mart}._date(p, 'date', 'rev_object');
    obj := {mart}._enum(p ->> 'object', (SELECT array_agg(object) FROM {mart}.object), 'object', 'rev_object');
    IF dt IS NULL OR obj IS NULL THEN
        RAISE EXCEPTION 'rev_object: date и object обязательны' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    seg := {mart}._enum(p ->> 'segment', ARRAY['member', 'resident', 'guest'], 'segment', 'rev_object');
    y := dt - 1;
    sat := dt + ((6 - extract(isodow FROM dt)::int + 7) % 7);     -- ближайшая суббота с даты отчёта
    IF sat = dt THEN sat := dt + 7; END IF;
    RETURN (
    WITH r AS (SELECT * FROM {mart}._rev(y - 364, y, seg, NULL) WHERE object = obj),
    fc AS (SELECT target, temp_c FROM {mart}.forecast WHERE issued = (SELECT max(issued) FROM {mart}.forecast WHERE issued <= dt)
             AND target IN (sat, sat + 1)),
    fit AS (   -- пик загрузки выходных дней от температуры (прошлые выходные, объект работал)
        SELECT regr_slope(pk, t) AS b, regr_intercept(pk, t) AS a, count(*) AS n
        FROM (SELECT c.d, c.temp_c AS t, max(o.people) * 100.0 / ob.capacity AS pk
              FROM {mart}.occupancy_hour o JOIN {mart}.cal c USING (d) JOIN {mart}.object ob USING (object)
              WHERE o.object = obj AND o.d <= y AND c.is_weekend GROUP BY c.d, c.temp_c, ob.capacity) z)
    SELECT jsonb_build_object(
        'date', dt, 'yesterday', y, 'object', obj,
        'name', (SELECT name FROM {mart}.object WHERE object = obj),
        'direction', (SELECT direction FROM {mart}.object WHERE object = obj),
        'capacity', (SELECT capacity FROM {mart}.object WHERE object = obj),
        'kpi', jsonb_build_object(
            'revenue', (SELECT sum(amount) FROM r WHERE d = y),
            'revenue_yoy', {mart}._pct((SELECT sum(amount) FROM r WHERE d = y), (SELECT sum(amount) FROM r WHERE d = y - 364)),
            'visits', {mart}._guests(y, y, 'obj:' || obj, seg, NULL),
            'visits_yoy', {mart}._pct({mart}._guests(y, y, 'obj:' || obj, seg, NULL), {mart}._guests(y - 364, y - 364, 'obj:' || obj, seg, NULL)),
            'peak', {mart}._peak(obj, y),
            'rating', (SELECT rating FROM {mart}.rating_day WHERE object = obj AND d = y),
            'rating_3d_ago', (SELECT rating FROM {mart}.rating_day WHERE object = obj AND d = y - 3),
            'negative_3d', (SELECT neg_3d FROM {mart}.rating_day WHERE object = obj AND d = y)),
        'hourly', (SELECT jsonb_agg(jsonb_build_object('date', g::date,
                          'values', (SELECT jsonb_agg(coalesce((SELECT people FROM {mart}.occupancy_hour o
                                                                WHERE o.object = obj AND o.d = g::date AND o.hour = h), 0) ORDER BY h)
                                     FROM generate_series(9, 21) h)) ORDER BY g)
                   FROM generate_series(y - 2, y, interval '1 day') g),
        'hours', (SELECT jsonb_agg(h ORDER BY h) FROM generate_series(9, 21) h),
        'sales', (SELECT jsonb_agg(jsonb_build_object('name', i.name, 'qty', x.qty, 'revenue', x.amount,
                                                      'yoy', {mart}._pct(x.amount, x.ly)) ORDER BY x.amount DESC)
                  FROM (SELECT item_id, sum(qty) FILTER (WHERE d = y) AS qty, sum(amount) FILTER (WHERE d = y) AS amount,
                               sum(amount) FILTER (WHERE d = y - 364) AS ly
                        FROM r GROUP BY item_id) x JOIN {mart}.item i USING (item_id) WHERE x.amount > 0),
        'reviews', (SELECT jsonb_agg(jsonb_build_object('date', d, 'hour', hour, 'platform', platform, 'rating', rating,
                                                        'body', body) ORDER BY rating, d DESC, hour DESC)
                    FROM (SELECT * FROM {mart}.review WHERE object = obj AND d BETWEEN y - 2 AND y
                          ORDER BY rating, d DESC, hour DESC LIMIT 4) z),
        'forecast', (SELECT jsonb_build_object('days', jsonb_agg(jsonb_build_object('date', target, 'temp', temp_c) ORDER BY target),
                                               'temp_max', max(temp_c),
                                               'expected_peak_pct', CASE WHEN (SELECT n FROM fit) >= 8
                                                   THEN round((SELECT a + b * max(fc.temp_c) FROM fit)) END)
                     FROM fc HAVING count(*) > 0)));
END $fn$;
