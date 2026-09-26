import type { WidgetProps } from "./types";
import { useFilters, usePeriod } from "../platform/hooks";

const PERIOD_LABELS: Record<string, string> = { month: "Month", quarter: "Quarter", ytd: "YTD", mat: "MAT" };

/** Глобальный контрол периода (п. 3 ТЗ): тип периода, месяц и строка сравнения. Живёт в шапке. */
export function PeriodWidget(_: WidgetProps) {
  const { period, types, months, comparison, setType, setMonth } = usePeriod();
  return (
    <div className="period-control" data-widget="period">
      <div className="segmented segmented--sm" role="group" aria-label="Тип периода">
        {types.map((t) => (
          <button key={t} aria-pressed={period.type === t} onClick={() => setType(t)}>{PERIOD_LABELS[t] ?? t}</button>
        ))}
      </div>
      <div className="field field--bare">
        <select value={period.month} onChange={(e) => setMonth(e.target.value)} aria-label="Период">
          {months.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
        </select>
      </div>
      <span className="compare">{comparison}</span>
    </div>
  );
}

/** Глобальные фильтры view (п. 18, 26 ТЗ) по dashboard.yaml; зависимости — depends_on. */
export function FiltersWidget(_: WidgetProps) {
  const { items, set } = useFilters();
  if (items.length === 0) return null;
  return (
    <section className="filters" data-widget="filters">
      {items.map((f) => (
        <label className="field" key={f.key} data-part="filter" data-filter={f.key}>
          <span className="field__label">{f.def.label}</span>
          <select
            className={f.value !== null ? "is-set" : ""}
            value={f.value ?? ""}
            disabled={f.disabled}
            onChange={(e) => set(f.key, e.target.value === "" ? null : e.target.value)}
          >
            <option value="">{f.allLabel}</option>
            {f.options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </label>
      ))}
    </section>
  );
}
