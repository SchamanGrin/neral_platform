// Публичный API платформы для виджетов сценариев (import ... from "@platform"): headless-хуки, контекст,
// форматирование, типы и стандартные виджеты — их можно обернуть, а не переписывать с нуля.
export * from "./hooks";
export { useDashboard, type Dashboard } from "./context";
export { flattenTokens } from "./customize";
export * from "../format";
export type * from "../api";
export type { WidgetProps } from "../widgets/types";
export { PLATFORM_WIDGETS } from "../widgets/registry";
export { KpiCardsWidget } from "../widgets/KpiCardsWidget";
export { MapWidget } from "../widgets/MapWidget";
export { TableWidget } from "../widgets/TableWidget";
export { FiltersWidget, PeriodWidget } from "../widgets/FiltersWidget";
export { Breadcrumb } from "../components/Breadcrumb";
