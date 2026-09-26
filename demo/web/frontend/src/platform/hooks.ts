// Headless-хуки виджетов: вся логика виджета (данные, контекст, действия) без разметки. Стандартные виджеты
// платформы — одна из отрисовок поверх них; сценарий может заменить отрисовку (scenarios/<id>/web/widgets/<type>/),
// взяв тот же хук, и виджет останется связан с общим контекстом страницы.
import { useMemo } from "react";
import type { FilterDef, MetricDef, MetricValue, NodeData, PeriodType, Screen, WidgetConfig } from "../api";
import { addMonths, comparisonLabel, parseMonth, periodLabel } from "../format";
import { useDashboard } from "./context";

// ---------------------------------------------------------------- период

/** Месяцы, для которых есть база прошлого года: окно «год назад» не раньше первого месяца данных. */
export function periodOptions(type: PeriodType, period: { min_month: string; max_month: string }): string[] {
  const { min_month, max_month } = period;
  const first = addMonths(min_month, type === "mat" ? 23 : 12);
  const out: string[] = [];
  for (let m = max_month; m >= first; m = addMonths(m, -1)) {
    const { mo } = parseMonth(m);
    // квартал — последний месяц квартала (текущий неполный — последний фактический)
    if (type === "quarter" && m !== max_month && mo % 3 !== 2) continue;
    out.push(m);
  }
  return out;
}

function fitPeriod(type: PeriodType, month: string, period: { min_month: string; max_month: string }): string {
  const opts = periodOptions(type, period);
  if (opts.includes(month)) return month;
  if (type === "quarter") {
    const { y, mo } = parseMonth(month);
    const hit = opts.find((m) => { const p = parseMonth(m); return p.y === y && Math.floor(p.mo / 3) === Math.floor(mo / 3); });
    if (hit) return hit;
  }
  return opts[0];
}

export function usePeriod() {
  const { meta, period, setPeriod } = useDashboard();
  const months = useMemo(() => periodOptions(period.type, meta.period), [period.type, meta.period]);
  return {
    period,
    types: meta.periods,
    months: months.map((m) => ({ value: m, label: periodLabel(period.type, m) })),
    comparison: comparisonLabel(period.type, period.month),
    setType: (t: PeriodType) => setPeriod({ type: t, month: fitPeriod(t, period.month, meta.period) }),
    setMonth: (m: string) => setPeriod({ ...period, month: m }),
  };
}

// ---------------------------------------------------------------- фильтры

export interface FilterItem {
  key: string;
  def: FilterDef;
  value: string | null;
  allLabel: string;
  options: { value: string; label: string }[];
  disabled: boolean;
}

/** Фильтры view с зависимостями из dashboard.yaml: варианты сужаются выбранными родителями, несовместимые
 *  значения нижних уровней сбрасываются. Единственный вариант показывается вместо «все» и не выбирается. */
export function useFilters() {
  const { meta, viewDef, options, filters, setFilters } = useDashboard();
  const available = (key: string, f: Record<string, string | null>) => {
    const deps = meta.filters[key].depends_on ?? [];
    return (options[key] ?? []).filter((o) => deps.every((d) => !f[d] || String(o.parents[d]) === f[d]));
  };
  const items: FilterItem[] = viewDef.filters.map((key) => {
    const def = meta.filters[key];
    const opts = available(key, filters);
    const parentSet = (def.depends_on ?? []).some((d) => filters[d]);
    const labels = opts.map((o) => ({
      value: String(o.value),
      label: o.context && !parentSet ? `${o.text} (${o.context})` : o.text,
    }));
    const unique = [...new Map(labels.map((l) => [l.value, l])).values()];
    const single = unique.length === 1 && !filters[key];
    return {
      key, def, value: filters[key] ?? null,
      allLabel: single ? unique[0].label : def.all ?? "Все",
      options: single ? [] : unique,
      disabled: unique.length <= 1 && !filters[key],
    };
  });
  const set = (key: string, value: string | null) => {
    const f = { ...filters, [key]: value };
    for (const k of viewDef.filters) {
      if (f[k] && !available(k, f).some((o) => String(o.value) === f[k])) f[k] = null;
    }
    setFilters(Object.fromEntries(Object.entries(f).filter(([, v]) => v !== null)) as Record<string, string>);
  };
  return { items, set };
}

/** Подписи выбранных значений фильтров keys: «Уход за лицом › Увлажнение › Крем …». */
export function useFilterPath(keys: string[] = []): string[] {
  const { meta, options, filters } = useDashboard();
  return keys.filter((k) => filters[k] && meta.filters[k]).map((k) => {
    const o = (options[k] ?? []).find((x) => String(x.value) === filters[k]);
    return o?.text ?? String(filters[k]);
  });
}

// ---------------------------------------------------------------- KPI

export interface KpiCard {
  def: MetricDef;
  value: MetricValue | undefined;
  selected: boolean;
}

/** Что делает выбор метрики на этой странице: красит карту, сортирует таблицу — по виджетам view. */
export function useMetricTarget(): { label: string; hint: (name: string) => string; reset: string } {
  const { viewDef } = useDashboard();
  const types = new Set(viewDef.widgets.map((w) => w.type));
  if (types.has("map")) return { label: "на карте", hint: (n) => `Окрасить карту по ${n}`, reset: "Вернуть все KPI на карте" };
  if (types.has("table")) return { label: "в таблице", hint: (n) => `Сортировать таблицу по ${n}`, reset: "Сортировать по первой метрике" };
  return { label: "", hint: (n) => n, reset: "" };
}

export function useKpiCards() {
  const { defs, screen, selected, setSelected, loading } = useDashboard();
  const metrics = screen?.node.metrics;
  const cards: KpiCard[] = defs.map((d) => ({ def: d, value: metrics?.[d.metric], selected: selected === d.metric }));
  return {
    cards,
    target: useMetricTarget(),
    loading,
    /** Первая загрузка view: значений ещё нет — скелетон, а не прочерки. */
    pending: loading && !metrics,
    toggle: (metric: string) => setSelected(selected === metric ? null : metric),
  };
}

// ---------------------------------------------------------------- навигация по иерархии

export function useHierarchy() {
  const { screen, setNode } = useDashboard();
  return {
    path: screen?.path ?? [],
    node: screen?.node ?? null,
    childType: screen?.child_type ?? null,
    children: screen?.children ?? [],
    go: setNode,
    drill: (n: NodeData) => n.has_children && setNode(n.id),
  };
}

// ---------------------------------------------------------------- карта и таблица

export interface MapSettings {
  tooltip_manager?: boolean;
  tooltip_values?: boolean;
  filter_path?: string[];
  filter_path_all?: string;
  cluster_from?: number;
}

export function useMapWidget(config: WidgetConfig) {
  const d = useDashboard();
  const settings = config as MapSettings;
  return {
    screen: d.screen as Screen | null,
    background: d.background,
    view: d.view,
    defs: d.defs,
    selected: d.selected,
    loading: d.loading,
    notice: d.notice,
    error: d.error,
    settings,
    hierarchy: useHierarchy(),
    filterPath: useFilterPath(settings.filter_path),
  };
}

export function useTable(config: WidgetConfig, limit = 200) {
  const d = useDashboard();
  const settings = config as { filter_path?: string[]; filter_path_all?: string };
  const h = useHierarchy();
  // сортировка — по метрике, выбранной на KPI-карточке, иначе по первой метрике view
  const by = d.selected ?? d.defs[0]?.metric;
  const rows = useMemo(
    () => [...h.children].sort((a, b) => (b.metrics[by]?.value ?? -Infinity) - (a.metrics[by]?.value ?? -Infinity)),
    [h.children, by],
  );
  return {
    defs: d.defs,
    rows: rows.slice(0, limit),
    total: rows.length,
    sortedBy: by,
    loading: d.loading,
    error: d.error,
    notice: d.notice,
    settings,
    hierarchy: h,
    filterPath: useFilterPath(settings.filter_path),
  };
}
