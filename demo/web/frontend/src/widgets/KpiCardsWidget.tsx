import type React from "react";
import type { WidgetProps } from "./types";
import { useKpiCards } from "../platform/hooks";
import { ARROW, formatDelta, formatValue, trendLabel } from "../format";

/** KPI-карточки: значение метрик узла и выбор метрики для карты или таблицы страницы (п. 6, 9–11 ТЗ).
 *  Публичные части для CSS сценария: data-part="kpi-card|kpi-title|kpi-value|kpi-delta|kpi-sub", data-status. */
export function KpiCardsWidget(_: WidgetProps) {
  const { cards, target, pending, toggle } = useKpiCards();
  return (
    <section className="kpis" data-widget="kpi_cards" style={{ "--kpi-count": cards.length } as React.CSSProperties}>
      {cards.map(({ def: d, value: m, selected }) => (
        <button
          key={d.metric}
          className="kpi"
          data-part="kpi-card"
          data-metric={d.metric}
          data-status={m?.status ?? "no_data"}
          aria-pressed={selected}
          data-selected-label={target.label}
          title={selected ? target.reset : target.hint(d.metric_name)}
          onClick={() => toggle(d.metric)}
        >
          <div className="kpi__title" data-part="kpi-title">{d.metric_name}</div>
          <div className={`kpi__value${pending ? " skeleton" : ""}`} data-part="kpi-value">{formatValue(d, m?.value)}</div>
          <div className={`kpi__delta st-${m?.status ?? "no_data"}${pending ? " skeleton" : ""}`} data-part="kpi-delta">
            {formatDelta(d, m?.yoy)} YoY
            {m && m.trend !== "no_data" && (
              <span className="arrow" title={`Тренд: ${trendLabel(m.trend)}`}>{ARROW[m.trend]}</span>
            )}
          </div>
          <div className="kpi__sub" data-part="kpi-sub">
            {m?.short_term != null ? `${formatDelta(d, m.short_term)} к предыдущему периоду` : " "}
          </div>
        </button>
      ))}
    </section>
  );
}
