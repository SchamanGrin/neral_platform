// Страница Larch Valley для платформы: два дашборда — «Выручка · утро» (обзор → направление → объект) и «Маркетинг и
// источники» (обзор → канал). Положение — в адресе (?v=…&dir=…), чтобы ссылку на экран можно было переслать.
// Данные — функции sql/api*.sql через клиент @platform, конфиг — dashboard.yaml.
import { useCallback, useEffect, useMemo, useState } from "react";
import type { ScenarioProps } from "@platform";
import { type Config, type Meta, useFn } from "./src/api";
import { addDays, dayMonth, longDate } from "./src/format";
import { interestName, MarketingChannel, MarketingOverview } from "./src/Marketing";
import { RevenueDirection, RevenueObject, RevenueOverview } from "./src/Revenue";
import { Failure, Loading } from "./src/ui";
import "./src/styles.css";

export interface Route {
  view: "revenue" | "marketing";
  date: string;               // дата отчёта утреннего дашборда
  seg: string | null;
  fmt: string | null;
  dir: string | null;
  obj: string | null;
  to: string;                 // конец периода маркетинга
  per: string;
  b2x: string;
  interest: string | null;
  ch: string | null;
}

const KEYS: Record<keyof Route, string> = {
  view: "v", date: "date", seg: "seg", fmt: "fmt", dir: "dir", obj: "obj", to: "to", per: "per", b2x: "b2x",
  interest: "int", ch: "ch",
};

function defaults(c: Config): Route {
  const preset = c.presets.find((p) => p.key === c.default_preset) ?? c.presets[0];
  return { view: "revenue", date: preset.date, seg: null, fmt: null, dir: null, obj: null, to: c.marketing.default_to,
    per: c.marketing.default_period, b2x: "all", interest: null, ch: null };
}

function readRoute(c: Config): Route {
  const q = new URLSearchParams(window.location.search);
  const r = defaults(c) as unknown as Record<string, string | null>;
  for (const [k, short] of Object.entries(KEYS)) {
    const v = q.get(short);
    if (v) r[k] = v;
  }
  return r as unknown as Route;
}

function writeRoute(c: Config, r: Route) {
  const d = defaults(c) as unknown as Record<string, string | null>;
  const q = new URLSearchParams();
  for (const [k, short] of Object.entries(KEYS)) {
    const v = (r as unknown as Record<string, string | null>)[k];
    if (v && v !== d[k]) q.set(short, v);
  }
  const s = q.toString();
  window.history.pushState(null, "", `${window.location.pathname}${s ? `?${s}` : ""}`);
}

/** Начало сезона курорта для даты (как season_start в витрине): сезон из meta.seasons или день после конца. */
function seasonStart(meta: Meta, day: string): string {
  const md = day.slice(5);
  const year = Number(day.slice(0, 4));
  const last = (m: string) => (`${year}-${m}` <= day ? `${year}-${m}` : `${year - 1}-${m}`);
  for (const s of Object.values(meta.seasons)) {
    const inside = s.from <= s.to ? md >= s.from && md <= s.to : md >= s.from || md <= s.to;
    if (inside) return last(s.from);
  }
  return addDays(Object.values(meta.seasons).map((s) => last(s.to)).sort().slice(-1)[0], 1);
}

export default function LarchValleyPage({ client }: ScenarioProps) {
  const [config, setConfig] = useState<Config | null>(null);
  const [error, setError] = useState<string | null>(null);
  const meta = useFn<Meta>(client, "meta", {});
  useEffect(() => {
    client.config<Config>().then(setConfig).catch((e) => setError(String(e)));
  }, [client]);
  if (error || meta.error) return <div className="lv"><Failure error={error ?? meta.error ?? ""} /></div>;
  if (!config || !meta.data) return <div className="lv"><Loading /></div>;
  return <Dashboard client={client} config={config} meta={meta.data} />;
}

function Dashboard({ client, config, meta }: ScenarioProps & { config: Config; meta: Meta }) {
  const [route, setRoute] = useState<Route>(() => readRoute(config));
  useEffect(() => {
    const on = () => setRoute(readRoute(config));
    window.addEventListener("popstate", on);
    return () => window.removeEventListener("popstate", on);
  }, [config]);
  const go = useCallback((r: Partial<Route>) => {
    setRoute((cur) => {
      const next = { ...cur, ...r };
      writeRoute(config, next);
      return next;
    });
    window.scrollTo({ top: 0 });
  }, [config]);
  const period = useMemo(() => {
    const p = config.marketing.periods[route.per];
    const from = p?.days ? addDays(route.to, -(p.days - 1)) : seasonStart(meta, route.to);
    return { from, to: route.to };
  }, [config, meta, route.per, route.to]);
  const maxDate = addDays(meta.period.max, 1);
  const props = { client, config, route, go };
  return (
    <div className="lv">
      <header className="lv-header">
        <div className="lv-brand">
          <a href="/" className="lv-logo" title="Все демосценарии" aria-label="Все демосценарии">
            <svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true"><rect width="34" height="34" rx="9" fill="#2E5E46" />
              <path d="M17 7 L24 19 H20 L25 27 H9 L14 19 H10 Z" fill="#F3F5F4" /></svg>
          </a>
          <div>
            <div className="lv-brand-name">Larch Valley</div>
            <div className="lv-muted">Golf &amp; Resort · Урал</div>
          </div>
          <nav className="lv-tabs" aria-label="Дашборды">
            {Object.entries(config.views).map(([k, v]) => (
              <button key={k} className={route.view === k ? "on" : ""} aria-current={route.view === k ? "page" : undefined}
                onClick={() => go({ view: k as Route["view"], dir: null, obj: null, ch: null })}>{v.name}</button>
            ))}
          </nav>
        </div>
        {route.view === "revenue" ? (
          <div className="lv-when">
            <div className="lv-when-text">
              <b>{longDate(route.date)}</b>
              <span className="lv-muted">Данные на 06:00 · вчера — {dayMonth(addDays(route.date, -1))}</span>
            </div>
            <span className="lv-seg" role="group" aria-label="Дата показа">
              {config.presets.map((p) => (
                <button key={p.key} className={route.date === p.date ? "on" : ""} onClick={() => go({ date: p.date })}>{p.name}</button>
              ))}
            </span>
            <label className="lv-date"><span className="lv-sr">Дата отчёта</span>
              <input type="date" value={route.date} min={addDays(meta.period.min, 22)} max={maxDate}
                onChange={(e) => e.target.value && go({ date: e.target.value })} /></label>
          </div>
        ) : (
          <div className="lv-when">
            <div className="lv-when-text">
              <b>{dayMonth(period.from)} – {dayMonth(period.to)} {period.to.slice(0, 4)}</b>
              <span className="lv-muted">Mango, 1С Фитнес, iiko, Метрика, Директ, VK, Telegram, карты</span>
            </div>
            <label className="lv-date"><span className="lv-sr">Конец периода</span>
              <input type="date" value={route.to} min={addDays(meta.period.min, 30)} max={meta.period.max}
                onChange={(e) => e.target.value && go({ to: e.target.value })} /></label>
          </div>
        )}
      </header>
      <div className="lv-note">{config.note}</div>
      {route.view === "revenue" ? (
        <>
          <div className="lv-filters" role="group" aria-label="Гости">
            <span className="lv-muted">Гости:</span>
            <button className={`lv-chip ${!route.seg ? "on" : ""}`} onClick={() => go({ seg: null })}>Все</button>
            {Object.entries(config.segments).map(([k, v]) => (
              <button key={k} className={`lv-chip ${route.seg === k ? "on" : ""}`} onClick={() => go({ seg: route.seg === k ? null : k })}>{v}</button>
            ))}
            <span className="lv-sep" />
            {Object.entries(config.formats).map(([k, v]) => (
              <button key={k} className={`lv-chip ${route.fmt === k ? "on" : ""}`} onClick={() => go({ fmt: route.fmt === k ? null : k })}>{v}</button>
            ))}
            <span className="lv-filters-aside lv-muted">Все юрлица вместе · 1С Фитнес + iiko + бронирования</span>
          </div>
          {route.obj ? <RevenueObject {...props} /> : route.dir ? <RevenueDirection {...props} /> : <RevenueOverview {...props} />}
        </>
      ) : (
        <>
          <div className="lv-filters" role="group" aria-label="Период и срез">
            <span className="lv-muted">Период:</span>
            {Object.entries(config.marketing.periods).map(([k, v]) => (
              <button key={k} className={`lv-chip ${route.per === k ? "on" : ""}`} onClick={() => go({ per: k })}>{v.name}</button>
            ))}
            <span className="lv-sep" />
            {[["all", "B2C + B2B"], ["b2c", "B2C"], ["b2b", "B2B"]].map(([k, v]) => (
              <button key={k} className={`lv-chip ${route.b2x === k ? "on" : ""}`} onClick={() => go({ b2x: k })}>{v}</button>
            ))}
            <span className="lv-sep" />
            <label className="lv-select"><span className="lv-muted">Интерес:</span>
              <select value={route.interest ?? ""} onChange={(e) => go({ interest: e.target.value || null })}>
                <option value="">все направления</option>
                {["golf", "golf_academy", "leisure", "fnb", "houses", "events"].map((i) => (
                  <option key={i} value={i}>{interestName(config, i)}</option>
                ))}
              </select>
            </label>
          </div>
          {route.ch ? <MarketingChannel {...props} period={period} /> : <MarketingOverview {...props} period={period} />}
        </>
      )}
    </div>
  );
}
