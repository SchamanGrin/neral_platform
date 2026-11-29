// Виджеты страницы Ауревии: type из dashboard.yaml → компонент и место на странице.
import { FiltersWidget, PeriodWidget } from "./FiltersWidget";
import { KpiCardsWidget } from "./KpiCardsWidget";
import { MapWidget } from "./MapWidget";
import { TableWidget } from "./TableWidget";
import type { WidgetEntry } from "./types";

export const WIDGETS: Record<string, WidgetEntry> = {
  period: { component: PeriodWidget, placement: "header" },
  filters: { component: FiltersWidget, placement: "main" },
  kpi_cards: { component: KpiCardsWidget, placement: "main" },
  map: { component: MapWidget, placement: "main" },
  table: { component: TableWidget, placement: "main" },
};

export function resolveWidget(type: string): WidgetEntry | null {
  return WIDGETS[type] ?? null;
}
