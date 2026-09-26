// Данные страницы Ауревии: конфиг (dashboard.yaml) и функции её витрины page, screen, groups (sql/api.sql) через
// клиент платформы. Статусы и стрелки приходят готовыми — фронтенд их не вычисляет.
import type { ScenarioClient } from "@platform";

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

/** dashboard.yaml Ауревии (схема — core/neral_core/schema/dashboard.schema.json). */
interface DashboardYaml {
  title: string;
  note?: string | null;
  periods?: PeriodType[];
  metrics: Record<string, {
    name: string; short?: string; yoy_kind: MetricDef["yoy_kind"]; value_unit: string; yoy_unit: MetricDef["yoy_unit"];
    unit_label?: string; digits?: number; higher_is_better?: boolean;
  }>;
  filters?: Record<string, FilterDef>;
  views: Record<ViewId, { label: string; hierarchy: string; metrics: string[]; filters?: string[]; widgets: WidgetConfig[] }>;
}

/** Функция page: то, чего нет в конфиге. */
interface PageData {
  period: Meta["period"];
  thresholds: Record<string, { status_threshold: number | null; trend_threshold: number | null }>;
  roots: Record<string, string>;
  filters: FilterOptions;
}

interface NodeSelf extends Pick<Screen, "node" | "path" | "outline"> {
  parent_id: string | null;
}
type NodeChildren = Pick<Screen, "child_type" | "children" | "geometry">;

const PERIODS: PeriodType[] = ["month", "quarter", "ytd", "mat"];
const nonEmpty = (f: Filters) => Object.fromEntries(Object.entries(f).filter(([, v]) => v !== null && v !== ""));

export function aureviaApi(client: ScenarioClient) {
  let page: Promise<PageData> | null = null;
  const pageData = () => (page ??= client.fn<PageData>("page"));
  return {
    /** Описание страницы: конфиг + период, пороги и корни иерархий из витрины. */
    async meta(): Promise<Meta> {
      const [d, p] = await Promise.all([client.config<DashboardYaml>(), pageData()]);
      return {
        id: client.id, slug: client.slug, title: d.title, note: d.note ?? null, period: p.period,
        periods: d.periods ?? PERIODS,
        metrics: Object.entries(d.metrics).map(([k, v]) => ({
          metric: k, metric_name: v.name, short: v.short ?? v.name, yoy_kind: v.yoy_kind, value_unit: v.value_unit,
          yoy_unit: v.yoy_unit, unit_label: v.unit_label ?? null, digits: v.digits ?? null,
          higher_is_better: v.higher_is_better ?? true, status_threshold: p.thresholds[k]?.status_threshold ?? null,
          trend_threshold: p.thresholds[k]?.trend_threshold ?? null,
        })),
        filters: d.filters ?? {},
        views: Object.fromEntries(Object.entries(d.views).map(([k, v]) => [k, {
          label: v.label, root: p.roots[v.hierarchy], metrics: v.metrics, filters: v.filters ?? [], widgets: v.widgets,
        }])),
      };
    },
    filters: async () => (await pageData()).filters,
    background: () => client.file<GeoJSON.FeatureCollection>("background.geojson"),
    /** Экран: узел и дети — два параллельных вызова; нет данных в узле после фильтров — поднимаемся к родителю
     *  с данными (adjusted). */
    async screen(view: ViewId, node: string, period: Period, f: Filters, signal: AbortSignal): Promise<Screen> {
      const base = { view, period: period.type, month: period.month, filters: nonEmpty(f) };
      for (let id = node; ;) {
        const [me, kids] = await Promise.all([
          client.fn<NodeSelf>("node_self", { ...base, node: id }, signal),
          client.fn<NodeChildren>("node_children", { ...base, node: id }, signal),
        ]);
        const noData = Object.values(me.node.metrics).every((m) => m.status === "no_data");
        if (!noData || me.parent_id === null) {
          return { view, node: me.node, requested_node: node, adjusted: id !== node, path: me.path, outline: me.outline, ...kids };
        }
        id = me.parent_id;
      }
    },
    /** groups — дерево «точка или группа → родительская группа»; ответ — группа → метрики и ответственный. */
    groups(view: ViewId, node: string, period: Period, f: Filters, groups: Record<string, string>, signal: AbortSignal) {
      return client.fn<Record<string, GroupData>>("groups",
        { view, node, period: period.type, month: period.month, filters: nonEmpty(f), groups }, signal);
    },
  };
}

export type ScenarioApi = ReturnType<typeof aureviaApi>;
