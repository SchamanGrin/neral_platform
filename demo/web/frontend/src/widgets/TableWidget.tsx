import type { WidgetProps } from "./types";
import { useTable } from "../platform/hooks";
import { ARROW, formatDelta, formatValue } from "../format";
import { Breadcrumb } from "../components/Breadcrumb";

/** Таблица дочерних узлов с метриками view и drill-down по клику (hierarchy + metric_values) — для сценариев
 *  без карты. Строки — по убыванию метрики, выбранной на KPI-карточке (иначе первой); на уровне точек — первые 200. */
export function TableWidget({ config }: WidgetProps) {
  const { defs, rows, total, sortedBy, loading, error, notice, settings, hierarchy, filterPath } = useTable(config);
  return (
    <section className="tableblock" data-widget="table">
      <div className="mapbar">
        {hierarchy.path.length > 0 ? <Breadcrumb path={hierarchy.path} onGo={hierarchy.go} /> : <span />}
        <div className="product-path">{filterPath.length ? filterPath.join(" › ") : settings.filter_path_all ?? ""}</div>
      </div>
      {error && <div className="error">{error}</div>}
      {notice && <div className="table__notice">{notice}</div>}
      <div className={`table__scroll${loading ? " is-loading" : ""}`}>
        <table className="table" data-part="table">
          <thead>
            <tr>
              <th>{rows[0]?.level_name ?? ""}</th>
              {defs.map((d) => (
                <th key={d.metric} className="num" colSpan={2} aria-sort={d.metric === sortedBy ? "descending" : undefined}>
                  {d.metric_name}{d.metric === sortedBy ? " ↓" : ""}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((n) => (
              <tr key={n.id} className={n.has_children ? "is-drill" : ""} data-part="table-row"
                  onClick={() => hierarchy.drill(n)}>
                <td className="table__name">{n.name}</td>
                {defs.map((d) => {
                  const m = n.metrics[d.metric];
                  return [
                    <td key={`${d.metric}-v`} className="num">{formatValue(d, m?.value)}</td>,
                    <td key={`${d.metric}-y`} className={`num st-${m?.status ?? "no_data"}`} data-status={m?.status ?? "no_data"}>
                      {formatDelta(d, m?.yoy)}
                      {m && m.trend !== "no_data" && <span className="arrow">{ARROW[m.trend]}</span>}
                    </td>,
                  ];
                })}
              </tr>
            ))}
          </tbody>
        </table>
        {total > rows.length && <div className="table__more">Показаны {rows.length} из {total}</div>}
      </div>
    </section>
  );
}
