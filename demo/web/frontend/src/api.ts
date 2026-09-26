// Контракт API (web/api/main.py). Статусы и стрелки приходят готовыми — фронтенд их не вычисляет.

export type ViewId = "cd" | "ce";
export type PeriodType = "month" | "quarter" | "ytd" | "mat";
export type Status = "positive" | "neutral" | "negative" | "no_data";
export type Trend = "up" | "down" | "flat" | "no_data";

export interface MetricDef {
  metric: string;
  metric_name: string;
  yoy_kind: "growth" | "delta";
  value_unit: "rub" | "units" | "pct" | "units_per_sku_outlet_month";
  yoy_unit: "pct" | "pp";
  higher_is_better: boolean;
  status_threshold: number;
  trend_threshold: number;
}

export interface Meta {
  brand: string;
  period: { min_month: string; max_month: string };
  metrics: MetricDef[];
  views: Record<ViewId, { root: string; metrics: string[] }>;
}

export interface Product {
  sku_id: string;
  sku_name: string;
  brand: string;
  category: string;
  subcategory: string;
  subcategory_key: string;
}

export interface Retailer {
  retailer_id: number;
  retailer_name: string;
  channel_id: number;
  channel_name: string;
}

export interface FilterOptions {
  products: Product[];
  retailers: Retailer[];
}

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
  type: "geo" | "outlet";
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
  properties: { node_id: string; parent_id: string | null; view: ViewId; level: number; name: string; lx: number; ly: number };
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

export interface Filters {
  brand: string | null;
  category: string | null;
  subcategory_key: string | null;
  sku: string | null;
  channel: number | null;
  retailer: number | null;
}

export interface Period {
  type: PeriodType;
  month: string; // YYYY-MM-01 — последний месяц периода
}

async function get<T>(url: string, signal?: AbortSignal): Promise<T> {
  const r = await fetch(url, { signal });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return (await r.json()) as T;
}

export const fetchMeta = () => get<Meta>("/api/meta");
export const fetchFilters = () => get<FilterOptions>("/api/filters");
export const fetchBackground = () => get<GeoJSON.FeatureCollection>("/api/geo/background");

export function fetchScreen(view: ViewId, node: string, period: Period, f: Filters, signal: AbortSignal) {
  const p = new URLSearchParams({ view, node, period: period.type, month: period.month });
  for (const [k, v] of Object.entries(f)) if (v !== null && v !== "") p.set(k, String(v));
  return get<Screen>(`/api/screen?${p}`, signal);
}
