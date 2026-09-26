// Контракт API платформы (web/api/main.py). Статусы и стрелки приходят готовыми — фронтенд их не вычисляет.

export type ViewId = string;
export type PeriodType = "month" | "quarter" | "ytd" | "mat";
export type Status = "positive" | "neutral" | "negative" | "no_data";
export type Trend = "up" | "down" | "flat" | "no_data";

export interface MetricDef {
  metric: string;
  metric_name: string;
  short: string;
  yoy_kind: "growth" | "delta";
  value_unit: string; // rub | units | pct | своя единица сценария (тогда unit_label, digits)
  yoy_unit: "pct" | "pp";
  unit_label: string | null;
  digits: number | null;
  higher_is_better: boolean;
  status_threshold: number | null;
  trend_threshold: number | null;
}

export interface FilterDef {
  label: string;
  all?: string;
  source: string;
  value: string;
  text?: string;
  depends_on?: string[];
  context?: string;
}

/** Запись виджета в dashboard.yaml: type и настройки по контракту виджета. */
export interface WidgetConfig {
  type: string;
  id?: string;
  [setting: string]: unknown;
}

export interface ViewDef {
  label: string;
  root: string;
  metrics: string[];
  filters: string[];
  widgets: WidgetConfig[];
}

export interface Meta {
  id: string;
  slug: string;
  title: string;
  note: string | null;
  period: { min_month: string; max_month: string };
  periods: PeriodType[];
  metrics: MetricDef[];
  filters: Record<string, FilterDef>;
  views: Record<ViewId, ViewDef>;
  built_at: string;
}

export interface FilterOption {
  value: string | number;
  text: string;
  parents: Record<string, string | number>;
  context?: string;
}

export type FilterOptions = Record<string, FilterOption[]>;

export interface MetricValue {
  value: number | null;
  yoy: number | null;
  short_term: number | null;
  trend_value: number | null;
  status: Status;
  trend: Trend;
}

export interface NodeData {
  id: string;
  name: string;
  type: string; // geo | outlet | свой тип листа сценария
  level: number;
  level_name: string;
  manager_name: string | null;
  manager_position: string | null;
  lat: number | null;
  lon: number | null;
  metrics: Record<string, MetricValue>;
  has_children: boolean;
  no_data?: boolean;
}

export interface NodeFeature extends GeoJSON.Feature<GeoJSON.Polygon | GeoJSON.MultiPolygon> {
  properties: { node_id: string; parent_id: string | null; view: string; level: number; name: string; lx: number; ly: number };
}

export interface Screen {
  view: ViewId;
  node: NodeData;
  requested_node: string;
  adjusted: boolean;
  path: { id: string; name: string; level_name: string }[];
  child_type: "geo" | "outlet";
  children: NodeData[];
  geometry: GeoJSON.FeatureCollection<GeoJSON.Polygon | GeoJSON.MultiPolygon, NodeFeature["properties"]> | null;
  outline: NodeFeature | null;
}

/** Группа точек листа (кластер карты): метрики по суммам её точек и ответственный (интерфейс group_values). */
export interface GroupData {
  manager_name: string | null;
  manager_position: string | null;
  metrics: Record<string, MetricValue>;
}

/** Значения фильтров: ключ из dashboard.yaml → значение строкой (null — «все»). */
export type Filters = Record<string, string | null>;

export interface Period {
  type: PeriodType;
  month: string; // YYYY-MM-01 — последний месяц периода
}

export interface ScenarioCard {
  id: string;
  slug: string;
  title: string;
  version: string;
  status: "building" | "ready" | "failed";
  built_at: string;
  attempt_at: string;
  dashboard_title?: string;
  note?: string | null;
  views?: string[];
  unavailable?: boolean;
}

async function post<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return (await r.json()) as T;
}

async function get<T>(url: string, signal?: AbortSignal): Promise<T> {
  const r = await fetch(url, { signal });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return (await r.json()) as T;
}

export const fetchScenarios = () => get<ScenarioCard[]>("/api/scenarios");
export function scenarioApi(slug: string) {
  const base = `/api/${encodeURIComponent(slug)}`;
  return {
    meta: () => get<Meta>(`${base}/meta`),
    filters: () => get<FilterOptions>(`${base}/filters`),
    background: () => get<GeoJSON.FeatureCollection>(`${base}/geo/background`),
    theme: () => get<Record<string, unknown>>(`${base}/web/theme.json`),
    overridesCss: `${base}/web/overrides.css`,
    screen(view: ViewId, node: string, period: Period, f: Filters, signal: AbortSignal) {
      const p = new URLSearchParams({ view, node, period: period.type, month: period.month });
      for (const [k, v] of Object.entries(f)) if (v !== null && v !== "") p.set(k, v);
      return get<Screen>(`${base}/screen?${p}`, signal);
    },
    /** groups — дерево «точка или группа → родительская группа»; ответ — группа → метрики и ответственный. */
    groups(view: ViewId, node: string, period: Period, f: Filters, groups: Record<string, string>, signal: AbortSignal) {
      const filters = Object.fromEntries(Object.entries(f).filter(([, v]) => v !== null && v !== ""));
      return post<Record<string, GroupData>>(`${base}/groups`,
        { view, node, period: period.type, month: period.month, filters, groups }, signal);
    },
  };
}

export type ScenarioApi = ReturnType<typeof scenarioApi>;
