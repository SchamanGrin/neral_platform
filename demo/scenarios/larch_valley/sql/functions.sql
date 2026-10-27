-- Служебные функции и metric_values Larch Valley в {mart}. Ставятся на staging и повторно после подмены (тело plpgsql
-- хранит имя схемы текстом). Функции страницы — sql/api.sql.

-- ---------------------------------------------------------------- параметры
-- неизвестный ключ параметров — invalid_parameter_value (web отвечает 422)
CREATE OR REPLACE FUNCTION {mart}._keys(p jsonb, allowed text[], fn text) RETURNS void
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE bad text;
BEGIN
    SELECT string_agg(k, ', ') INTO bad FROM jsonb_object_keys(coalesce(p, '{}')) k WHERE k <> ALL (allowed);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '%: неизвестные параметры: %', fn, bad USING ERRCODE = 'invalid_parameter_value';
    END IF;
END $$;

-- дата YYYY-MM-DD в периоде данных (+1 день: дата отчёта после последнего дня данных); NULL — если ключа нет
CREATE OR REPLACE FUNCTION {mart}._date(p jsonb, k text, fn text) RETURNS date
LANGUAGE plpgsql STABLE AS $$
DECLARE v text := p ->> k; d date; lo date; hi date;
BEGIN
    IF v IS NULL THEN RETURN NULL; END IF;
    IF v !~ '^\d{4}-\d{2}-\d{2}$' THEN
        RAISE EXCEPTION '%: % — дата YYYY-MM-DD', fn, k USING ERRCODE = 'invalid_parameter_value';
    END IF;
    d := v::date;
    SELECT (value ->> 'min')::date, (value ->> 'max')::date + 1 INTO lo, hi FROM {mart}.meta WHERE key = 'period';
    IF d < lo OR d > hi THEN
        RAISE EXCEPTION '%: % вне периода данных (% … %)', fn, k, lo, hi USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN d;
END $$;

-- значение из справочника или ошибка
CREATE OR REPLACE FUNCTION {mart}._enum(v text, allowed text[], k text, fn text) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF v IS NOT NULL AND v <> ALL (allowed) THEN
        RAISE EXCEPTION '%: % — одно из %', fn, k, array_to_string(allowed, ', ') USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN v;
END $$;

-- ---------------------------------------------------------------- сезоны (meta.seasons из config.yaml)
CREATE OR REPLACE FUNCTION {mart}._in_md(d date, f text, t text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN f <= t THEN to_char(d, 'MM-DD') BETWEEN f AND t
                ELSE to_char(d, 'MM-DD') >= f OR to_char(d, 'MM-DD') <= t END
$$;

-- последняя дата «MM-DD» не позже d
CREATE OR REPLACE FUNCTION {mart}._last_md(d date, md text) RETURNS date
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN to_date(extract(year FROM d)::int || '-' || md, 'YYYY-MM-DD') <= d
                THEN to_date(extract(year FROM d)::int || '-' || md, 'YYYY-MM-DD')
                ELSE to_date((extract(year FROM d)::int - 1) || '-' || md, 'YYYY-MM-DD') END
$$;

-- сезон дня: summer | winter | shoulder
CREATE OR REPLACE FUNCTION {mart}.season_key(d date) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT coalesce((SELECT k FROM jsonb_each((SELECT value FROM {mart}.meta WHERE key = 'seasons')) s(k, v)
                     WHERE {mart}._in_md(d, v ->> 'from', v ->> 'to')), 'shoulder')
$$;

-- первый день текущего сезона (межсезонья — день после конца последнего сезона)
CREATE OR REPLACE FUNCTION {mart}.season_start(d date) RETURNS date
LANGUAGE sql STABLE AS $$
    WITH s AS (SELECT k, v FROM jsonb_each((SELECT value FROM {mart}.meta WHERE key = 'seasons')) s(k, v))
    SELECT coalesce(
        (SELECT {mart}._last_md(d, v ->> 'from') FROM s WHERE {mart}._in_md(d, v ->> 'from', v ->> 'to')),
        (SELECT max({mart}._last_md(d, v ->> 'to')) + 1 FROM s))
$$;

-- объект работает в день d
CREATE OR REPLACE FUNCTION {mart}.is_open(p_object text, d date) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT {mart}._in_md(d, open_from, open_to) FROM {mart}.object WHERE object = p_object
$$;

-- ---------------------------------------------------------------- metric_values (контракт core/neral_core/checks.py)
-- Узлы: resort → dir:<направление> → obj:<объект>. period: day — «вчера» (p_month − 1), week — 7 дней по вчера,
-- season — с начала сезона по вчера. p_month — дата отчёта. Метрики:
--   revenue  value ₽; yoy % к тем же дням год назад (−364); short_term % к плану (курорт и направления, без фильтров);
--   guests   value — уникальные визиты (сумма по дням периода); yoy %.
-- status: yoy ≥ 0 — positive, иначе negative; нет базы — no_data. trend не используется (flat).
-- filters: segment, format.
CREATE OR REPLACE FUNCTION {mart}.metric_values(
    p_node text, p_scope text, p_period text, p_month date, p_filters jsonb DEFAULT '{}')
RETURNS TABLE (node_id text, node_name text, node_type text, level smallint, level_name text, metric text,
               value numeric, yoy numeric, short_term numeric, trend_value numeric, status text, trend text)
LANGUAGE plpgsql STABLE AS $fn$
#variable_conflict use_column
DECLARE
    y date := p_month - 1;
    a date;
    seg text := p_filters ->> 'segment';
    fmt text := p_filters ->> 'format';
BEGIN
    PERFORM {mart}._keys(p_filters, ARRAY['segment', 'format'], 'metric_values');
    a := CASE p_period WHEN 'day' THEN y WHEN 'week' THEN y - 6 WHEN 'season' THEN {mart}.season_start(y) END;
    IF a IS NULL THEN
        RAISE EXCEPTION 'metric_values: period — day | week | season' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN QUERY
    WITH nodes AS (
        SELECT 'resort'::text AS id, 'Курорт'::text AS name, NULL::text AS parent, 1::smallint AS lvl, 'Курорт'::text AS lname
        UNION ALL SELECT 'dir:' || direction, name, 'resort', 2::smallint, 'Направление' FROM {mart}.direction
        UNION ALL SELECT 'obj:' || object, name, 'dir:' || direction, 3::smallint, 'Объект' FROM {mart}.object),
    t AS (SELECT * FROM nodes WHERE (p_scope = 'self' AND id = p_node) OR (p_scope = 'children' AND parent = p_node)),
    s AS (
        SELECT t.id, sum(sd.amount) FILTER (WHERE sd.d BETWEEN a AND y) AS cur,
               sum(sd.amount) FILTER (WHERE sd.d BETWEEN a - 364 AND y - 364) AS ly
        FROM t JOIN {mart}.sale_day sd
          ON t.id = 'resort' OR t.id = 'dir:' || sd.direction OR t.id = 'obj:' || sd.object
        WHERE (sd.d BETWEEN a AND y OR sd.d BETWEEN a - 364 AND y - 364)
          AND (seg IS NULL OR sd.segment = seg) AND (fmt IS NULL OR sd.format = fmt)
        GROUP BY t.id),
    pl AS (
        SELECT t.id, sum(p.amount) AS plan FROM t JOIN {mart}.plan_day p
          ON t.id = 'resort' OR t.id = 'dir:' || p.direction
        WHERE p.d BETWEEN a AND y AND seg IS NULL AND fmt IS NULL GROUP BY t.id),
    g AS (
        SELECT t.id, sum(gd.guests) FILTER (WHERE gd.d BETWEEN a AND y) AS cur,
               sum(gd.guests) FILTER (WHERE gd.d BETWEEN a - 364 AND y - 364) AS ly
        FROM t JOIN {mart}.guest_day gd ON gd.scope = CASE WHEN t.id = 'resort' THEN 'all' ELSE t.id END
        WHERE (gd.d BETWEEN a AND y OR gd.d BETWEEN a - 364 AND y - 364)
          AND (seg IS NULL OR gd.segment = seg) AND (fmt IS NULL OR gd.format = fmt)
        GROUP BY t.id),
    v AS (
        SELECT t.id, t.name, t.lvl, t.lname, 'revenue'::text AS m, coalesce(s.cur, 0) AS val, s.ly,
               round((coalesce(s.cur, 0) / nullif(pl.plan, 0) - 1) * 100, 2) AS vs_plan
        FROM t LEFT JOIN s USING (id) LEFT JOIN pl USING (id)
        UNION ALL
        SELECT t.id, t.name, t.lvl, t.lname, 'guests', coalesce(g.cur, 0), g.ly, NULL
        FROM t LEFT JOIN g USING (id))
    SELECT v.id, v.name, 'resort'::text, v.lvl, v.lname, v.m, round(v.val, 2),
           round((v.val / nullif(v.ly, 0) - 1) * 100, 2), v.vs_plan, NULL::numeric,
           CASE WHEN v.ly IS NULL OR v.ly = 0 THEN 'no_data' WHEN v.val >= v.ly THEN 'positive' ELSE 'negative' END,
           'flat'::text
    FROM v ORDER BY v.id, v.m;
END
$fn$;
