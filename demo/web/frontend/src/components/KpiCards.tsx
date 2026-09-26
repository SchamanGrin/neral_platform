import type { MetricDef, MetricValue } from "../api";
import { ARROW, formatDelta, formatValue, trendLabel } from "../format";

interface Props {
  defs: MetricDef[];
  metrics: Record<string, MetricValue> | undefined;
  selected: string | null;
  loading: boolean;
  onSelect: (metric: string) => void;
}

/** Три KPI-карточки: отображение KPI и одновременно переключатель режима карты (п. 6, 9–11 ТЗ). */
export function KpiCards({ defs, metrics, selected, loading, onSelect }: Props) {
  return (
    <section className="kpis">
      {defs.map((d) => {
        const m = metrics?.[d.metric];
        const pending = loading && !metrics;
        return (
          <button
            key={d.metric}
            className="kpi"
            aria-pressed={selected === d.metric}
            title={selected === d.metric ? "Вернуть три KPI на карте" : `Окрасить карту по ${d.metric_name}`}
            onClick={() => onSelect(d.metric)}
          >
            <div className="kpi__title">{d.metric_name}</div>
            <div className={`kpi__value${pending ? " skeleton" : ""}`}>{formatValue(d, m?.value)}</div>
            <div className={`kpi__delta st-${m?.status ?? "no_data"}${pending ? " skeleton" : ""}`}>
              {formatDelta(d, m?.yoy)} YoY
              {m && m.trend !== "no_data" && (
                <span className="arrow" title={`Тренд: ${trendLabel(m.trend)}`}>{ARROW[m.trend]}</span>
              )}
            </div>
            <div className="kpi__sub">
              {m?.short_term != null ? `${formatDelta(d, m.short_term)} к предыдущему периоду` : " "}
            </div>
          </button>
        );
      })}
    </section>
  );
}
