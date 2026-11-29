import type { MetricDef, NodeData } from "../api";
import { ARROW, formatDelta, formatValue, NO_DATA } from "../format";

interface Props {
  node: NodeData;
  defs: MetricDef[];
  showManager: boolean;
  showValues: boolean;
  /** Метрики узла ещё считаются (кластер карты). */
  pending?: boolean;
  x: number;
  y: number;
  bounds: { width: number; height: number };
}

/** Hover-карточка: все KPI view независимо от режима карты (п. 15, 25 ТЗ). Ответственный и значения —
 *  по настройкам виджета (tooltip_manager, tooltip_values). */
export function Tooltip({ node, defs, showManager, showValues, pending, x, y, bounds }: Props) {
  const w = 300;
  const left = x + 16 + w > bounds.width ? x - w - 16 : x + 16;
  const top = Math.min(Math.max(8, y - 20), Math.max(8, bounds.height - 300));
  return (
    <div className="tooltip" data-part="map-tooltip" style={{ left, top }}>
      <div className="tooltip__name">{node.name}</div>
      {showManager && node.manager_name && (
        <div className="tooltip__person">
          {node.manager_name}
          <span>{node.manager_position}</span>
        </div>
      )}
      {node.type === "outlet" && <div className="tooltip__person"><span>Точка продаж</span></div>}
      {pending && <div className="tooltip__person"><span>Метрики кластера считаются…</span></div>}
      {!pending && defs.map((d) => {
        const m = node.metrics[d.metric];
        return (
          <div className="tooltip__metric" key={d.metric}>
            <div className="tooltip__mname">
              <span>{d.metric_name}</span>
              {showValues && <span>{formatValue(d, m?.value)}</span>}
            </div>
            <div className={`tooltip__line st-${m?.status ?? "no_data"}`}>
              {m?.yoy != null ? `${formatDelta(d, m.yoy)} YoY` : `${NO_DATA} YoY`}
              {m && m.trend !== "no_data" && <span className="arrow">{ARROW[m.trend]}</span>}
            </div>
            <div className="tooltip__line">
              {m?.short_term != null ? `${formatDelta(d, m.short_term)} к предыдущему периоду` : `${NO_DATA} к предыдущему периоду`}
            </div>
          </div>
        );
      })}
    </div>
  );
}
