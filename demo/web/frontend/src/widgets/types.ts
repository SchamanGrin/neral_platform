import type { ComponentType } from "react";
import type { WidgetConfig } from "../api";

/** Пропсы любого виджета — платформы или сценария: запись виджета из dashboard.yaml (type + настройки). */
export interface WidgetProps {
  config: WidgetConfig;
}

/** Где виджет стоит на странице: header — шапка рядом с названием, main — основной поток сверху вниз. */
export type Placement = "header" | "main";

export interface WidgetEntry {
  component: ComponentType<WidgetProps>;
  placement: Placement;
}
