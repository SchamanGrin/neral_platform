// Мост между CSS-токенами и картой: MapLibre и canvas не читают CSS-переменные сами.
import type { Status } from "./api";

export interface Theme {
  status: Record<Status, string>;
  statusSoft: Record<Status, string>;
  land: string;
  landLine: string;
  node: string;
  nodeHover: string;
  nodeLine: string;
  outline: string;
  ink: string;
  surface: string;
  font: string;
  donutSize: number;
  donutWidth: number;
}

export function readTheme(): Theme {
  const cs = getComputedStyle(document.documentElement);
  const v = (name: string) => cs.getPropertyValue(name).trim();
  return {
    status: {
      positive: v("--status-positive"),
      neutral: v("--status-neutral"),
      negative: v("--status-negative"),
      no_data: v("--status-no-data"),
    },
    statusSoft: {
      positive: v("--status-positive-soft"),
      neutral: v("--status-neutral-soft"),
      negative: v("--status-negative-soft"),
      no_data: v("--status-no-data-soft"),
    },
    land: v("--map-land"),
    landLine: v("--map-land-line"),
    node: v("--map-node"),
    nodeHover: v("--map-node-hover"),
    nodeLine: v("--map-node-line"),
    outline: v("--map-outline"),
    ink: v("--ink"),
    surface: v("--bg-surface"),
    font: v("--font"),
    donutSize: Number(v("--donut-size")) || 18,
    donutWidth: Number(v("--donut-width")) || 5,
  };
}

/** Сегменты бублика: три равных сегмента (Sell-out, Volume, Share — порядок view) или одно кольцо.
 *  Возвращает дуги [начальный угол, конечный угол] в градусах от 12 часов по часовой стрелке. */
export function donutArcs(n: number, gapDeg = 10): [number, number][] {
  if (n === 1) return [[0, 360]];
  const step = 360 / n;
  return Array.from({ length: n }, (_, i) => [i * step + gapDeg / 2, (i + 1) * step - gapDeg / 2]);
}
