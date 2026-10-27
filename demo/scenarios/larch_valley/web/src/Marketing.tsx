// Дашборд «Маркетинг и источники»: каналы от бюджета до выручки и детализация канала по кампаниям.
import { useState } from "react";
import type { ScenarioClient } from "@platform";
import { type ChannelData, type Config, type MarketingData, useFn } from "./api";
import { money, num, pct, rub } from "./format";
import { Bar, Delta, Failure, Kpi, Loading, Section } from "./ui";
import type { Route } from "../index";

interface Props {
  client: ScenarioClient;
  config: Config;
  route: Route;
  go: (r: Partial<Route>) => void;
  period: { from: string; to: string };
}

const DOW = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"];

function mktParams(route: Route, period: Props["period"]) {
  const p: Record<string, unknown> = { from: period.from, to: period.to };
  if (route.b2x !== "all") p.b2x = route.b2x;
  if (route.interest) p.interest = route.interest;
  return p;
}

export function MarketingOverview({ client, route, go, period }: Props) {
  const { data, error } = useFn<MarketingData>(client, "mkt_overview", mktParams(route, period));
  if (error) return <Failure error={error} />;
  if (!data) return <Loading />;
  const k = data.kpi;
  const known = data.channels.filter((c) => c.channel !== "unknown");
  const maxShare = Math.max(...known.map((c) => Math.max(c.budget_share ?? 0, c.revenue_share ?? 0)), 1);
  const mx = Math.max(...data.missed_by_dow.map((x) => x.pct ?? 0), 1);
  return (
    <>
      <section className="lv-kpis lv-kpis-5" aria-label="Главные показатели">
        <Kpi label="Обращения" value={num(k.contacts)}><Delta v={k.contacts_yoy} suffix=" к прошлому году" /></Kpi>
        <Kpi label="Источник известен" value={pct(k.known_pct, 0, false)}>
          <span className="lv-plan">
            <span className="lv-plan-bar lv-target"><span className="neg" style={{ width: `${k.known_pct ?? 0}%` }} />
              <i style={{ left: `${k.known_target}%` }} /></span>
            <span className="lv-muted">цель — {k.known_target}%</span>
          </span>
        </Kpi>
        <Kpi label="Стоимость обращения" value={money(k.cost_per_contact)}><span className="lv-muted">бюджет {rub(k.budget)}</span></Kpi>
        <Kpi label="Выручка новых гостей" value={rub(k.revenue)}>
          <span className="lv-muted">{k.revenue_per_rub != null ? `${num(k.revenue_per_rub, 1)} ₽ на 1 ₽ бюджета` : "бюджет под фильтром не делится"}</span>
        </Kpi>
        <Kpi label="Пропущенные звонки" value={pct(k.missed_pct, 0, false)} tone="neg-t">
          <span className="lv-delta neg">в выходные {pct(k.missed_weekend_pct, 0, false)}</span>
        </Kpi>
      </section>
      <Section title="Каналы: от бюджета до выручки" aside="Выручка — все оплаты гостей канала от обращения до конца периода, все направления и юрлица">
        <div className="lv-scroll">
          <table className="lv-table lv-channels">
            <thead><tr><th>Канал</th><th>Бюджет</th><th>Обращения</th><th>Заявки</th><th>Оплаты</th><th>Выручка</th>
              <th>Стоимость обращения</th><th>Выручка на 1 ₽</th></tr></thead>
            <tbody>
              {data.channels.map((c) => (
                <tr key={c.channel} className={c.channel === "unknown" ? "unk" : ""}>
                  <td><button className="lv-linkbtn" onClick={() => go({ ch: c.channel })}>{c.name} →</button></td>
                  <td>{c.budget ? rub(c.budget) : "—"}</td><td>{num(c.contacts)}</td><td>{num(c.leads)}</td><td>{num(c.paid)}</td>
                  <td>{rub(c.revenue)}</td><td>{c.cost_per_contact ? money(c.cost_per_contact) : "—"}</td>
                  <td className={c.revenue_per_rub != null && c.revenue_per_rub < 2 ? "neg-t" : c.revenue_per_rub != null && c.revenue_per_rub >= 10 ? "pos-t" : ""}>
                    {c.revenue_per_rub != null ? `${num(c.revenue_per_rub, 1)} ₽` : "—"}</td>
                </tr>
              ))}
              <tr className="total"><td>Итого</td><td>{rub(data.total.budget)}</td><td>{num(data.total.contacts)}</td>
                <td>{num(data.total.leads)}</td><td>{num(data.total.paid)}</td><td>{rub(data.total.revenue)}</td>
                <td>{money(data.total.cost_per_contact)}</td><td>{data.total.revenue_per_rub != null ? `${num(data.total.revenue_per_rub, 1)} ₽` : "—"}</td></tr>
            </tbody>
          </table>
        </div>
      </Section>
      <div className="lv-row">
        <Section title="Доля бюджета против доли выручки" className="lv-grow" aside="выручка — каналы с известным источником">
          <div className="lv-legend"><span><i style={{ background: "#C9822B" }} />Бюджет</span><span><i style={{ background: "#1D5FA8" }} />Выручка</span></div>
          <div className="lv-pairs">
            {known.map((c) => (
              <div key={c.channel} className="lv-pair-row">
                <span>{c.name}</span>
                <span className="lv-pair-bars">
                  <span><Bar share={((c.budget_share ?? 0) / maxShare) * 100} color="#C9822B" /><b>{pct(c.budget_share, 0, false)}</b></span>
                  <span><Bar share={((c.revenue_share ?? 0) / maxShare) * 100} color="#1D5FA8" /><b>{pct(c.revenue_share, 0, false)}</b></span>
                </span>
              </div>
            ))}
          </div>
        </Section>
        <Section title="Пропущенные звонки по дням" className="lv-side">
          <div className="lv-dow">
            {data.missed_by_dow.map((x) => (
              <div key={x.dow} className="lv-dow-col">
                <span className="lv-hour-v">{pct(x.pct, 0, false)}</span>
                <span className={`lv-hour-bar ${(x.pct ?? 0) >= 15 ? "over" : "muted"}`} style={{ height: `${Math.round(((x.pct ?? 0) / mx) * 110)}px` }} />
                <span className="lv-hour-h">{DOW[x.dow - 1]}</span>
              </div>
            ))}
          </div>
          <div className="lv-footnote">Из {num(k.missed)} пропущенных <b>{num(k.missed_no_callback)} остались без перезвона</b> · звонков всего {num(k.calls)}.</div>
        </Section>
      </div>
      <Section title="B2B: корпоративы, корпоративные турниры, конференции">
        <div className="lv-kpis lv-kpis-plain">
          <div><div className="lv-lbl">Обращения</div><div className="lv-big sm">{num(data.b2b.contacts)}</div></div>
          <div><div className="lv-lbl">Сделки</div><div className="lv-big sm">{num(data.b2b.deals)}</div></div>
          <div><div className="lv-lbl">Выручка</div><div className="lv-big sm">{rub(data.b2b.revenue)}</div></div>
          <div><div className="lv-lbl">Средний чек</div><div className="lv-big sm">{rub(data.b2b.avg_deal)}</div></div>
        </div>
        <p className="lv-text">
          Средний чек B2B {data.b2b.avg_b2c ? `в ${num((data.b2b.avg_deal ?? 0) / data.b2b.avg_b2c)} раз выше B2C (${rub(data.b2b.avg_b2c)})` : ""}.
          {data.b2b.sources?.length ? ` Сделки: ${data.b2b.sources.map((s) => `${channelName(data, s.channel)} — ${s.deals}`).join(", ")}.` : ""}
        </p>
      </Section>
    </>
  );
}

function channelName(d: MarketingData, ch: string) {
  return d.channels.find((c) => c.channel === ch)?.name ?? ch;
}

export function MarketingChannel({ client, config, route, go, period }: Props) {
  const { data, error } = useFn<ChannelData>(client, "mkt_channel", { ...mktParams(route, period), channel: route.ch });
  const [pick, setPick] = useState(0);
  if (error) return <Failure error={error} />;
  if (!data) return <Loading />;
  const k = data.kpi;
  const camp = data.campaigns[Math.min(pick, data.campaigns.length - 1)];
  const buys = camp ? camp.buys ?? [] : data.buys ?? [];
  const btotal = buys.reduce((a, b) => a + b.amount, 0);
  const steps = camp ? [["Клики", camp.clicks ?? 0], ["Обращения", camp.contacts], ["Заявки", camp.leads], ["Оплаты", camp.paid]] as [string, number][] : [];
  const lmax = Math.log10((camp?.clicks ?? 1) + 1);
  return (
    <>
      <nav className="lv-crumbs" aria-label="Путь">
        <button className="lv-linkbtn" onClick={() => go({ ch: null })}>Все каналы</button>
        <span className="lv-muted"> › </span><b>{data.name}</b>
      </nav>
      <section className="lv-kpis">
        <Kpi label="Бюджет" value={k.budget ? rub(k.budget) : "—"}>
          {k.budget_share != null && <span className={`lv-delta ${k.budget_share > 50 ? "neg" : "flat"}`}>{pct(k.budget_share, 0, false)} всего бюджета</span>}
        </Kpi>
        <Kpi label="Обращения" value={num(k.contacts)}>
          <span className="lv-muted">{pct(k.contacts_share, 0, false)} всех обращений{k.cost_per_contact ? ` · ${money(k.cost_per_contact)} за обращение` : ""}</span>
        </Kpi>
        <Kpi label="Оплаты" value={num(k.paid)}><span className="lv-muted">{pct(k.paid_pct, 0, false)} обращений дошли до оплаты</span></Kpi>
        <Kpi label="Выручка гостей канала" value={rub(k.revenue)}>
          {k.revenue_per_rub != null && <span className={`lv-delta ${k.revenue_per_rub < (k.resort_revenue_per_rub ?? 0) ? "neg" : "pos"}`}>
            {num(k.revenue_per_rub, 1)} ₽ на 1 ₽ · по курорту {num(k.resort_revenue_per_rub, 1)} ₽</span>}
        </Kpi>
      </section>
      {data.campaigns.length > 0 && (
        <Section title="Кампании" aside="Нажмите на кампанию — ниже её путь до выручки">
          <div className="lv-scroll">
            <div className="lv-camps" role="list">
              <div className="lv-camp head" role="listitem"><span>Кампания · направление</span><span>Бюджет</span><span>Клики</span>
                <span>Обращения</span><span>Заявки</span><span>Оплаты</span><span>Выручка</span><span>На 1 ₽</span></div>
              {data.campaigns.map((c, i) => (
                <button key={c.campaign} className={`lv-camp ${i === pick ? "on" : ""}`} onClick={() => setPick(i)}>
                  <span><b>{c.name}</b><span className="lv-muted">{interestName(config, c.interest)} · {pct(c.budget_share, 0, false)} бюджета</span></span>
                  <span>{rub(c.budget)}</span><span>{num(c.clicks)}</span><span>{num(c.contacts)}</span><span>{num(c.leads)}</span>
                  <span>{num(c.paid)}</span><span>{rub(c.revenue)}</span>
                  <span className={c.revenue_per_rub != null && c.revenue_per_rub < 1 ? "neg-t" : c.revenue_per_rub != null && c.revenue_per_rub >= 3 ? "pos-t" : ""}>
                    {c.revenue_per_rub != null ? `${num(c.revenue_per_rub, 1)} ₽` : "—"}</span>
                </button>
              ))}
            </div>
          </div>
        </Section>
      )}
      <div className="lv-row">
        {camp && (
          <Section title={`${camp.name}: от клика до оплаты`} className="lv-grow">
            <div className="lv-funnel">
              {steps.map(([name, v]) => (
                <div key={name} className="lv-funnel-row">
                  <span className="lv-muted">{name}</span>
                  <span className="lv-funnel-bar"><span style={{ width: `${Math.max(3, Math.round((Math.log10(v + 1) / lmax) * 100))}%` }} /></span>
                  <b>{num(v)}</b>
                </div>
              ))}
            </div>
          </Section>
        )}
        <Section title={camp ? "Что купили гости кампании" : "Что купили гости канала"} className={camp ? "lv-side" : "lv-grow"}
          aside="все направления и юрлица">
          <div className="lv-wallet">
            {buys.map((b) => (
              <div key={b.direction}>
                <div className="lv-wallet-row"><span>{config.directions[b.direction]?.name}</span><b>{rub(b.amount)}</b></div>
                <Bar share={(b.amount / (btotal || 1)) * 100} color={config.directions[b.direction]?.color ?? "#1D5FA8"} />
              </div>
            ))}
            {!buys.length && <div className="lv-muted">Оплат в периоде нет</div>}
          </div>
          {btotal > 0 && <div className="lv-wallet-row lv-total"><span>Итого</span><b>{rub(btotal)}</b></div>}
        </Section>
      </div>
    </>
  );
}

export function interestName(config: Config, i: string) {
  return i === "golf_academy" ? "Гольф-академия" : config.directions[i]?.name ?? i;
}
