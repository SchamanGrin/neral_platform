// Реестр виджетов: виджеты платформы + виджеты сценариев (scenarios/<id>/web/widgets/<имя>/index.tsx).
// Поиск: виджет сценария с тем же именем заменяет виджет платформы только в своём сценарии (уровень 4
// кастомизации); type "<id>:<имя>" — новый виджет сценария. Код сценариев собирается вместе с фронтендом
// отдельными ленивыми чанками — в бандл другого сценария он не попадает.
import { lazy, type ComponentType } from "react";
import { FiltersWidget, PeriodWidget } from "./FiltersWidget";
import { KpiCardsWidget } from "./KpiCardsWidget";
import { MapWidget } from "./MapWidget";
import { TableWidget } from "./TableWidget";
import type { Placement, WidgetEntry, WidgetProps } from "./types";

export const PLATFORM_WIDGETS: Record<string, WidgetEntry> = {
  period: { component: PeriodWidget, placement: "header" },
  filters: { component: FiltersWidget, placement: "main" },
  kpi_cards: { component: KpiCardsWidget, placement: "main" },
  map: { component: MapWidget, placement: "main" },
  table: { component: TableWidget, placement: "main" },
};

type Loader = () => Promise<{ default: ComponentType<WidgetProps>; placement?: Placement }>;
const SCENARIO_WIDGETS = import.meta.glob("@scenarios/*/web/widgets/*/index.tsx") as Record<string, Loader>;

function scenarioLoader(scenario: string, name: string): Loader | undefined {
  const suffix = `/${scenario}/web/widgets/${name}/index.tsx`;
  const key = Object.keys(SCENARIO_WIDGETS).find((k) => k.endsWith(suffix));
  return key ? SCENARIO_WIDGETS[key] : undefined;
}

const lazyCache = new Map<string, ComponentType<WidgetProps>>();

export function resolveWidget(scenario: string, type: string): WidgetEntry | null {
  const [owner, name] = type.includes(":") ? type.split(":") : [scenario, type];
  const load = owner === scenario ? scenarioLoader(scenario, name) : undefined;
  if (load) {
    const key = `${scenario}/${name}`;
    if (!lazyCache.has(key)) lazyCache.set(key, lazy(load));
    return { component: lazyCache.get(key)!, placement: PLATFORM_WIDGETS[name]?.placement ?? "main" };
  }
  return type.includes(":") ? null : PLATFORM_WIDGETS[type] ?? null;
}

/** Сценарии, у которых есть свои виджеты (для диагностики и тестов). */
export const scenarioWidgetKeys = () => Object.keys(SCENARIO_WIDGETS);
