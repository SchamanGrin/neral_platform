import type { Status } from "../api";
import { donutArcs } from "../theme";

function arcPath(cx: number, cy: number, r: number, a0: number, a1: number): string {
  const p = (a: number) => [cx + r * Math.sin((a * Math.PI) / 180), cy - r * Math.cos((a * Math.PI) / 180)];
  if (a1 - a0 >= 360) return `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx - 0.01} ${cy - r}`;
  const [x0, y0] = p(a0);
  const [x1, y1] = p(a1);
  return `M ${x0} ${y0} A ${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1} ${y1}`;
}

/** SVG-разметка бублика — нужна строкой для HTML-подписей карты. Цвет сегмента = YoY status метрики. */
export function donutSvg(statuses: Status[], colors: Record<Status, string>, size: number, width: number): string {
  const r = (size - width) / 2;
  const c = size / 2;
  const paths = donutArcs(statuses.length)
    .map(([a0, a1], i) => `<path d="${arcPath(c, c, r, a0, a1)}" stroke="${colors[statuses[i]]}" stroke-width="${width}" fill="none"/>`)
    .join("");
  return `<svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" aria-hidden="true">${paths}</svg>`;
}
