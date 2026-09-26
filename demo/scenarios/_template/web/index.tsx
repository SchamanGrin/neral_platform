// Страница сценария для платформы: default-экспорт получает клиент API сценария и рисует что угодно. Здесь —
// минимальный образец: конфиг (dashboard.yaml) и функция витрины summary (sql/interfaces.sql, scenario.yaml → api),
// которую страница вызывает заново при смене периода. Дашборд с картой, фильтрами и drill-down —
// scenarios/aurevia/web: копировать и адаптировать можно, импортировать — нет.
import { useEffect, useState } from "react";
import type { ScenarioProps } from "@platform";
import "./styles.css";

interface Config {
  title: string;
  note: string;
  metrics: Record<string, { name: string }>;
  periods: Record<string, string>;
}

interface Summary {
  period: string;
  month: string;
  metrics: Record<string, { value: number | null; yoy: number | null; status: string }>;
}

const num = (x: number | null, digits = 0) =>
  x === null ? "—" : x.toLocaleString("ru-RU", { maximumFractionDigits: digits });

export default function Page({ client }: ScenarioProps) {
  const [config, setConfig] = useState<Config | null>(null);
  const [period, setPeriod] = useState("ytd");
  const [data, setData] = useState<Summary | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    client.config<Config>().then(setConfig).catch((e) => setError(String(e)));
  }, [client]);

  useEffect(() => {
    const ctl = new AbortController();
    client.fn<Summary>("summary", { period }, ctl.signal)
      .then(setData)
      .catch((e) => { if (!ctl.signal.aborted) setError(String(e)); });
    return () => ctl.abort();
  }, [client, period]);

  if (error) return <div className="tpl"><div className="tpl__error">Ошибка загрузки: {error}</div></div>;
  if (!config || !data) return <div className="tpl">Загрузка…</div>;
  return (
    <div className="tpl">
      <header className="tpl__header">
        <a href="/" title="Все демосценарии">‹</a> <b>{config.title}</b> <span className="tpl__note">{config.note}</span>
      </header>
      <div className="tpl__periods" role="group" aria-label="Период">
        {Object.entries(config.periods).map(([k, label]) => (
          <button key={k} aria-pressed={period === k} onClick={() => setPeriod(k)}>{label}</button>
        ))}
        <span className="tpl__note">по {data.month}</span>
      </div>
      <section className="tpl__cards" data-widget="kpi_cards">
        {Object.entries(config.metrics).map(([k, m]) => {
          const v = data.metrics[k];
          return (
            <div key={k} className="tpl__card" data-part="kpi-card" data-status={v?.status ?? "no_data"}>
              <div data-part="kpi-title">{m.name}</div>
              <div className="tpl__value" data-part="kpi-value">{num(v?.value ?? null)}</div>
              <div className="tpl__delta" data-part="kpi-delta">{v?.yoy == null ? "нет базы" : `${num(v.yoy, 1)}% YoY`}</div>
            </div>
          );
        })}
      </section>
    </div>
  );
}
