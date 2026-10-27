// Дашборд «Выручка · утро»: обзор курорта, детализация направления и объекта.
import { useState } from "react";
import type { ScenarioClient } from "@platform";
import { type Config, type DirectionData, type ObjectData, type Overview, type Signal, type Tile, useFn } from "./api";
import { dayLabel, dayMonth, dowShort, money, num, pct, plural, rub, shortDate } from "./format";
import { AlertIcon, Bar, Delta, Failure, Kpi, Loading, Section, Spark } from "./ui";
import type { Route } from "../index";

interface Props {
  client: ScenarioClient;
  config: Config;
  route: Route;
  go: (r: Partial<Route>) => void;
}

const DETAIL_OBJECTS = new Set(["pool", "rink"]);

function guestParams(route: Route) {
  const p: Record<string, unknown> = { date: route.date };
  if (route.seg) p.segment = route.seg;
  if (route.fmt) p.format = route.fmt;
  return p;
}

/** Текст главной метрики плитки — по числам функции rev_overview / rev_direction. */
export function metricText(t: { direction: string; metric: Record<string, any> | null }): string {
  const m = t.metric ?? {};
  switch (t.direction) {
    case "golf":
      return m.open
        ? `Раунды ${num(m.starts)} · загрузка поля ${num(m.load_pct)}%`
        : `Межсезонье · продлений членств вчера: ${num(m.renewals)}`;
    case "leisure": {
      const objs = (m.objects ?? []) as { name: string; visits: number; peak: { people: number; capacity: number; pct: number } | null }[];
      if (!objs.length) return "Объекты отдыха закрыты";
      return objs.map((o) => o.peak?.capacity
        ? `${o.name}: ${num(o.visits)} посещ., пик ${num(o.peak.people)} из ${num(o.peak.capacity)}`
        : `${o.name}: ${num(o.visits)} посещ.`).join(" · ");
    }
    case "fnb":
      return `${num(m.checks)} ${plural(m.checks ?? 0, "чек", "чека", "чеков")} · средний чек ${money(m.avg_check)}` +
        (m.avg_check_yoy != null ? ` (${pct(m.avg_check_yoy)})` : "");
    case "houses":
      return `Занято ${num(m.occupied)} из ${num(m.houses)}` + (m.avg_night ? ` · средняя ночь ${money(m.avg_night)}` : "");
    case "events": {
      const ev = (m.events ?? []) as { name: string }[];
      const head = ev.length ? `${ev.map((e) => e.name).join(", ")} · ` : "";
      return `${head}в работе ${num(m.open_deals)} ${plural(m.open_deals ?? 0, "заявка", "заявки", "заявок")} на ${rub(m.open_value)}`;
    }
  }
  return "";
}

function signalTarget(s: Signal, go: Props["go"]) {
  if (!s.direction) return () => go({ view: "marketing", dir: null, obj: null, ch: null });
  if (s.object && DETAIL_OBJECTS.has(s.object)) return () => go({ dir: s.direction, obj: s.object });
  return () => go({ dir: s.direction, obj: null });
}

export function Signals({ client, route, go }: Props) {
  const { data, error } = useFn<{ items: Signal[] }>(client, "signals", { date: route.date });
  return (
    <section className="lv-card lv-signals" aria-label="Требует внимания">
      <div className="lv-sec-head">
        <h2>Требует внимания сегодня</h2>
        {data && <span className="lv-muted">{data.items.length ? `${data.items.length} ${plural(data.items.length, "сигнал", "сигнала", "сигналов")}` : "сигналов нет"}</span>}
      </div>
      {error && <Failure error={error} />}
      {!data && !error && <Loading />}
      {data?.items.map((s) => (
        <button key={s.rank} className="lv-signal" data-part="signal" data-rule={s.rule} onClick={signalTarget(s, go)}>
          <span className="lv-signal-icon"><AlertIcon /></span>
          <span className="lv-signal-text">
            <span className="lv-signal-title">{s.title}</span>
            <span className="lv-signal-body">{s.body}</span>
          </span>
          <span className="lv-signal-impact">≈ {rub(s.impact)}<span className="lv-muted">влияние</span></span>
        </button>
      ))}
    </section>
  );
}

function TileCard({ t, onOpen }: { t: Tile; onOpen: () => void }) {
  const objects = t.open_objects.filter((o) => o !== "Членство в клубе");
  return (
    <button className={`lv-card lv-tile ${t.alert ? "alert" : ""}`} data-part="tile" data-direction={t.direction} onClick={onOpen}>
      <span className="lv-tile-head">
        <span>
          <span className="lv-tile-name">{t.name}</span>
          <span className="lv-tile-sub">{objects.join(", ") || "не работает"}</span>
        </span>
        <span className={`lv-dot ${t.alert ? "alert" : "ok"}`} aria-label={t.alert ? "есть сигнал" : "без сигналов"} />
      </span>
      <span className="lv-tile-rev">
        <span className="lv-tile-num">{t.revenue ? rub(t.revenue) : "0 ₽"}</span>
        {t.revenue > 0 && <Delta v={t.yoy} />}
      </span>
      <span className="lv-tile-metric">{metricText(t)}</span>
      <Spark values={t.spark} />
      <span className="lv-tile-foot">
        <span>{t.season_share != null ? `${num(t.season_share)}% выручки сезона` : ""}</span>
        <span className="lv-link">Детализация →</span>
      </span>
    </button>
  );
}

function DailyChart({ data, config }: { data: Overview; config: Config }) {
  const dirs = Object.keys(config.directions).filter((d) => data.daily[d]);
  const totals = data.days.map((_, i) => dirs.reduce((a, d) => a + (data.daily[d][i] ?? 0), 0));
  const mx = Math.max(...totals, 1);
  return (
    <div>
      <div className="lv-legend">
        {dirs.map((d) => <span key={d}><i style={{ background: config.directions[d].color }} />{config.directions[d].name}</span>)}
      </div>
      <div className="lv-scroll">
        <div className="lv-stack-chart" role="img" aria-label="Выручка по дням и направлениям за 14 дней">
          {data.days.map((day, i) => {
            const l = dayLabel(day);
            return (
              <div key={day} className="lv-stack-col">
                <span className="lv-stack-total">{(totals[i] / 1e6).toFixed(2).replace(".", ",")}</span>
                <div className="lv-stack" style={{ height: `${Math.round((totals[i] / mx) * 190)}px` }}>
                  {dirs.map((d) => (
                    <span key={d} style={{ flexGrow: data.daily[d][i] ?? 0, background: config.directions[d].color }} />
                  ))}
                </div>
                <span className={`lv-stack-day ${l.weekend ? "we" : ""}`}>{l.label}</span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

export function RevenueOverview(props: Props) {
  const { client, config, route, go } = props;
  const { data, error } = useFn<Overview>(client, "rev_overview", guestParams(route));
  if (error) return <Failure error={error} />;
  if (!data) return <Loading />;
  const k = data.kpi;
  const w = data.wallet;
  const wmax = Math.max(...(w.by_direction ?? []).map((x) => x.per_guest), 1);
  return (
    <>
      <section className="lv-kpis" aria-label="Главные показатели">
        <Kpi label="Выручка вчера" value={rub(k.revenue)}>
          <Delta v={k.revenue_yoy} suffix=" к прошлому году" />
          {k.revenue_vs_plan != null && <Delta v={k.revenue_vs_plan} suffix=" к плану" />}
        </Kpi>
        <Kpi label="За 7 дней" value={rub(k.week)}><Delta v={k.week_yoy} suffix=" к прошлому году" /></Kpi>
        <Kpi label={`С начала сезона · с ${dayMonth(data.season_start)}`} value={rub(k.season)}>
          {k.season_plan_pct != null ? (
            <span className="lv-plan">
              <span className="lv-plan-bar"><span className={k.season_plan_pct >= 100 ? "pos" : "neg"}
                style={{ width: `${Math.min(100, k.season_plan_pct)}%` }} /></span>
              <span className="lv-muted">{num(k.season_plan_pct)}% плана · план {rub(k.season_plan)}</span>
            </span>
          ) : <Delta v={k.season_yoy} suffix=" к прошлому году" />}
        </Kpi>
        <Kpi label="Гостей вчера" value={num(k.guests)}><Delta v={k.guests_yoy} suffix=" к прошлому году" /></Kpi>
      </section>
      <Signals {...props} />
      <section aria-label="Направления">
        <div className="lv-sec-head lv-sec-outer">
          <h2>Направления · вчера</h2>
          <span className="lv-muted">Порядок — по доле в выручке сезона · столбики — 14 дней</span>
        </div>
        <div className="lv-tiles">
          {data.tiles.map((t) => <TileCard key={t.direction} t={t} onOpen={() => go({ dir: t.direction, obj: null })} />)}
        </div>
      </section>
      <div className="lv-row">
        <Section title="Выручка по дням и направлениям" aside={`${dayMonth(data.days[0])} – ${dayMonth(data.days[13])} · млн ₽`} className="lv-grow">
          <DailyChart data={data} config={config} />
        </Section>
        <Section title="Выручка гостя за сезон" className="lv-side">
          <div className="lv-wallet-head">
            <span className="lv-big">{money(w.per_guest)}</span>
            <Delta v={w.yoy} suffix=" к прошлому сезону" />
          </div>
          <div className="lv-muted">в среднем на гостя, все юрлица · гостей: {num(w.guests)}</div>
          <div className="lv-wallet">
            {(w.by_direction ?? []).map((x) => (
              <div key={x.direction}>
                <div className="lv-wallet-row"><span>{config.directions[x.direction]?.name}</span><b>{money(x.per_guest)}</b></div>
                <Bar share={(x.per_guest / wmax) * 100} color={config.directions[x.direction]?.color ?? "#999"} />
              </div>
            ))}
          </div>
          {w.fnb_linked_pct != null && (
            <div className="lv-footnote">Чеки iiko без привязки к гостю ({num(100 - w.fnb_linked_pct)}%) в расчёт не входят.</div>
          )}
        </Section>
      </div>
    </>
  );
}

function Heat({ load }: { load: NonNullable<DirectionData["load"]> }) {
  const shade = (p: number) => p < 20 ? "#EEF1EF" : p < 40 ? "#C9D9CF" : p < 60 ? "#8DB09B" : p < 80 ? "#4F8266" : p <= 100 ? "#1E4231" : "#B4430F";
  return (
    <div className="lv-scroll">
      <div className="lv-heat" style={{ gridTemplateColumns: `64px repeat(${load.hours.length}, minmax(0, 1fr))` }}>
        <span />
        {load.hours.map((h) => <span key={h} className="lv-heat-h">{h}</span>)}
        {load.days.map((d, i) => (
          <HeatRow key={d} label={shortDate(d)} values={load.values[i] ?? []} shade={shade} />
        ))}
      </div>
    </div>
  );
}

function HeatRow({ label, values, shade }: { label: string; values: number[]; shade: (p: number) => string }) {
  return (
    <>
      <span className="lv-heat-d">{label}</span>
      {values.map((v, j) => (
        <span key={j} className="lv-heat-c" style={{ background: shade(v), color: v >= 60 ? "#fff" : "#15201A" }}>{v ? num(v) : ""}</span>
      ))}
    </>
  );
}

export function RevenueDirection(props: Props) {
  const { client, route, go } = props;
  const { data, error } = useFn<DirectionData>(client, "rev_direction", { ...guestParams(route), direction: route.dir });
  if (error) return <Failure error={error} />;
  if (!data) return <Loading />;
  const k = data.kpi;
  const m = (k.metric ?? {}) as Record<string, any>;
  const ex = data.extra ?? {};
  return (
    <>
      <nav className="lv-crumbs" aria-label="Путь">
        <button className="lv-linkbtn" onClick={() => go({ dir: null, obj: null })}>Курорт</button>
        <span className="lv-muted"> › </span><b>{data.name}</b>
        <button className="lv-linkbtn lv-crumbs-aside" onClick={() => go({ view: "marketing", interest: data.direction === "golf" ? "golf" : data.direction, dir: null, obj: null })}>
          Откуда пришли гости →
        </button>
      </nav>
      <section className="lv-kpis">
        <Kpi label="Выручка вчера" value={rub(k.revenue)}><Delta v={k.revenue_yoy} suffix=" к прошлому году" /></Kpi>
        <Kpi label="Главное вчера" value={<span className="lv-kpi-text">{metricText({ direction: data.direction, metric: m })}</span>} />
        <Kpi label="Гостей направления вчера" value={num(k.guests)} />
        <Kpi label={`С начала сезона · с ${dayMonth(data.season_start)}`} value={rub(k.season)}>
          {k.season_plan_pct != null && <span className="lv-muted">{num(k.season_plan_pct)}% плана · план {rub(k.season_plan)}</span>}
        </Kpi>
      </section>
      <div className="lv-row">
        <Section title="Выручка по видам услуг" className="lv-grow">
          <div className="lv-scroll">
            <table className="lv-table">
              <thead><tr><th>Вид</th><th>Вчера</th><th>7 дней</th><th>Сезон</th><th>Сезон к прошлому году</th></tr></thead>
              <tbody>
                {(data.items ?? []).map((i) => (
                  <tr key={i.kind}><td>{i.kind}</td><td>{rub(i.yesterday)}</td><td>{rub(i.week)}</td><td>{rub(i.season)}</td>
                    <td><Delta v={i.season_yoy} /></td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </Section>
        {data.direction === "golf" && ex.academy && (
          <Section title="Академия: пробное → абонемент" className="lv-side">
            <div className="lv-pair">
              <div><div className="lv-lbl">Пробных за неделю</div><div className="lv-big sm">{num(ex.academy.trials_week)}</div></div>
              <div><div className="lv-lbl">Купили абонемент</div><div className="lv-big sm">{num(ex.academy.converted)} из {num(ex.academy.trials)}</div></div>
            </div>
            <div className="lv-wallet">
              <div><div className="lv-wallet-row"><span>Конверсия, 4 недели</span><b className="neg-t">{pct(ex.academy.conversion, 0, false)}</b></div>
                <Bar share={ex.academy.conversion ?? 0} color="#B4430F" /></div>
              <div><div className="lv-wallet-row"><span>Год назад</span><b>{pct(ex.academy.conversion_ly, 0, false)}</b></div>
                <Bar share={ex.academy.conversion_ly ?? 0} color="#9FB3A7" /></div>
            </div>
            {ex.renewals && (ex.renewals.done > 0 || ex.renewals.done_ly > 0) && (
              <div className="lv-footnote">Продления членств на сезон {ex.renewals.season}: {num(ex.renewals.done)} · год назад к этой дате — {num(ex.renewals.done_ly)}</div>
            )}
          </Section>
        )}
        {data.direction === "events" && ex && (
          <Section title="Заявки в работе" className="lv-side">
            <div className="lv-big">{num(ex.open_deals)}</div>
            <div className="lv-muted">на {rub(ex.open_value)}</div>
          </Section>
        )}
      </div>
      {data.load && (
        <Section title={`Загрузка по часам · ${data.direction === "golf" ? "старты на поле" : data.objects?.find((o) => o.object === data.load!.object)?.name}`}
          aside={data.direction === "golf" ? "% лимита стартов в час" : "% вместимости, люди одновременно"}>
          <Heat load={data.load} />
        </Section>
      )}
      <Section title="Объекты">
        <div className="lv-objects">
          {(data.objects ?? []).filter((o) => o.object !== "membership").map((o) => (
            <button key={o.object} className="lv-object" disabled={!o.detail} onClick={() => go({ obj: o.object })}>
              <span className="lv-object-name">{o.name}{!o.open && <span className="lv-muted"> · закрыт</span>}</span>
              <span>{rub(o.revenue)} <Delta v={o.yoy} /></span>
              <span className="lv-muted">{o.visits ? `посещений: ${num(o.visits)}` : ""}{o.rating ? ` · рейтинг ${num(o.rating, 1)}` : ""}</span>
              {o.detail && <span className="lv-link">Детализация →</span>}
            </button>
          ))}
        </div>
      </Section>
      {!!data.events?.length && (
        <Section title={data.direction === "events" ? "Мероприятия сезона" : "События сезона и их эффект на курорт"}
          aside="Ресторан — к средней такой же дню недели без события">
          <div className="lv-scroll">
            <table className="lv-table">
              <thead><tr><th>Событие</th><th>Дата</th><th>Участники</th><th>Выручка</th><th>Ресторан</th><th>Гостевые дома</th></tr></thead>
              <tbody>
                {data.events.map((e) => (
                  <tr key={e.event_id}>
                    <td>{e.name}</td><td>{dayMonth(e.date)}{e.upcoming ? " · скоро" : ""}</td>
                    <td>{num(e.players)}{e.upcoming ? " рег." : ""}</td><td>{rub(e.value)}</td>
                    <td>{e.upcoming ? "—" : <Delta v={e.fnb_effect} />}</td>
                    <td className={e.upcoming && e.houses <= 2 ? "neg-t" : ""}>{num(e.houses)} из 5</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Section>
      )}
    </>
  );
}

export function RevenueObject(props: Props) {
  const { client, route, go } = props;
  const { data, error } = useFn<ObjectData>(client, "rev_object", { date: route.date, object: route.obj, ...(route.seg ? { segment: route.seg } : {}) });
  const [day, setDay] = useState(2);
  if (error) return <Failure error={error} />;
  if (!data) return <Loading />;
  const k = data.kpi;
  const cap = data.capacity ?? 0;
  const h = data.hourly[Math.min(day, data.hourly.length - 1)];
  const mx = Math.max(cap * 1.6, ...h.values, 1);
  const PX = 220;
  return (
    <>
      <nav className="lv-crumbs" aria-label="Путь">
        <button className="lv-linkbtn" onClick={() => go({ dir: null, obj: null })}>Курорт</button>
        <span className="lv-muted"> › </span>
        <button className="lv-linkbtn" onClick={() => go({ obj: null })}>{props.config.directions[data.direction]?.name}</button>
        <span className="lv-muted"> › </span><b>{data.name}</b>
      </nav>
      <section className="lv-kpis">
        <Kpi label="Выручка вчера" value={rub(k.revenue)}><Delta v={k.revenue_yoy} suffix=" к прошлому году" /></Kpi>
        <Kpi label="Посещения вчера" value={num(k.visits)}><Delta v={k.visits_yoy} suffix=" к прошлому году" /></Kpi>
        <Kpi label="Пик одновременно" value={k.peak ? `${num(k.peak.people)} из ${num(cap)}` : "—"}
          tone={k.peak && k.peak.pct > 100 ? "neg-t" : ""}>
          {k.peak && <span className={`lv-delta ${k.peak.pct > 100 ? "neg" : "pos"}`}>{num(k.peak.pct)}% · {k.peak.hour}:00–{k.peak.hour + 1}:00</span>}
        </Kpi>
        <Kpi label="Рейтинг на картах" value={k.rating != null ? num(k.rating, 1) : "—"}>
          {k.rating != null && k.rating_3d_ago != null && (
            <span className={`lv-delta ${k.rating < k.rating_3d_ago - 0.05 ? "neg" : "pos"}`}>
              {num(k.rating_3d_ago, 1)} → {num(k.rating, 1)} за 3 дня · негативных: {num(k.negative_3d)}
            </span>
          )}
        </Kpi>
      </section>
      <Section title="Сколько людей одновременно" aside={
        <span className="lv-seg" role="group" aria-label="День">
          {data.hourly.map((x, i) => <button key={x.date} className={i === day ? "on" : ""} onClick={() => setDay(i)}>{shortDate(x.date)}</button>)}
        </span>}>
        <div className="lv-scroll">
          <div className="lv-hours" role="img" aria-label={`Люди одновременно по часам, ${shortDate(h.date)}`}>
            {cap > 0 && <div className="lv-cap" style={{ bottom: `${Math.round((cap / mx) * PX) + 22}px` }}><span>Вместимость {num(cap)}</span></div>}
            {h.values.map((v, i) => (
              <div key={i} className="lv-hour">
                <span className="lv-hour-v">{v ? num(v) : ""}</span>
                <span className={`lv-hour-bar ${cap && v > cap ? "over" : ""}`} style={{ height: `${Math.round((v / mx) * PX)}px` }} />
                <span className="lv-hour-h">{data.hours[i]}</span>
              </div>
            ))}
          </div>
        </div>
      </Section>
      <div className="lv-row">
        <Section title="Продажи вчера" className="lv-grow">
          <table className="lv-table">
            <thead><tr><th>Позиция</th><th>Шт.</th><th>Выручка</th><th>К прошлому году</th></tr></thead>
            <tbody>
              {(data.sales ?? []).map((s) => (
                <tr key={s.name}><td>{s.name}</td><td>{num(s.qty)}</td><td>{rub(s.revenue)}</td><td><Delta v={s.yoy} /></td></tr>
              ))}
            </tbody>
          </table>
        </Section>
        <Section title="Отзывы с карт за 3 дня" aside="сначала негативные" className="lv-side">
          {!data.reviews?.length && <div className="lv-muted">Отзывов за 3 дня нет</div>}
          {(data.reviews ?? []).map((r, i) => (
            <div key={i} className="lv-review">
              <div className="lv-review-head"><span>{r.platform} · {dowShort(r.date)} {r.hour}:00</span>
                <b className={r.rating <= 3 ? "neg-t" : ""}>{r.rating} из 5</b></div>
              <div>{r.body}</div>
            </div>
          ))}
        </Section>
        {data.forecast && (
          <Section title="Ближайшие выходные" className="lv-side">
            <div className="lv-muted">Прогноз погоды {data.forecast.days.map((x) => dayMonth(x.date)).join(", ")}</div>
            <div className="lv-big">{data.forecast.temp_max > 0 ? "+" : ""}{num(data.forecast.temp_max)} °C</div>
            {data.forecast.expected_peak_pct != null && (
              <div>Ожидаемый пик — <b className={data.forecast.expected_peak_pct > 100 ? "neg-t" : ""}>≈{num(data.forecast.expected_peak_pct)}% вместимости</b> по прошлым выходным с такой погодой.</div>
            )}
          </Section>
        )}
      </div>
    </>
  );
}
