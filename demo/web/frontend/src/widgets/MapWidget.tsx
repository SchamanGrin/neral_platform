import maplibregl, {
  type ExpressionSpecification,
  type GeoJSONSource,
  type MapLayerMouseEvent,
  type Map as MLMap,
} from "maplibre-gl";
import { useEffect, useRef, useState } from "react";
import type { MetricDef, NodeData, Status } from "../api";
import { ARROW, formatDelta } from "../format";
import { useMapWidget } from "../platform/hooks";
import { donutArcs, readTheme, type Theme } from "../theme";
import { Breadcrumb } from "../components/Breadcrumb";
import { donutSvg } from "../components/Donut";
import { Tooltip } from "../components/Tooltip";
import type { WidgetProps } from "./types";

const EMPTY: GeoJSON.FeatureCollection = { type: "FeatureCollection", features: [] };
const CLUSTER_FROM = 300; // кластеризуем, если точек больше (п. 33 ТЗ); настройка cluster_from

const esc = (s: string) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]!);

function statusOf(n: NodeData, metric: string): Status {
  return n.metrics[metric]?.status ?? "no_data";
}

/** Картинки маркеров рисуются по запросу MapLibre (styleimagemissing): бублик, кольцо, число кластера. */
function drawImage(id: string, t: Theme): { width: number; height: number; data: Uint8ClampedArray } | null {
  const dpr = 2;
  const [kind, ...rest] = id.split(":");
  if (kind === "cnt") {
    const text = rest[0];
    const c = document.createElement("canvas");
    const ctx = c.getContext("2d")!;
    ctx.font = `600 ${11 * dpr}px ${t.font}`;
    c.width = Math.ceil(ctx.measureText(text).width) + 2 * dpr;
    c.height = 14 * dpr;
    ctx.font = `600 ${11 * dpr}px ${t.font}`;
    ctx.fillStyle = "#fff";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, c.width / 2, c.height / 2 + dpr);
    return { width: c.width, height: c.height, data: ctx.getImageData(0, 0, c.width, c.height).data };
  }
  if (kind !== "donut" && kind !== "ring") return null;
  const size = t.donutSize * dpr;
  const w = t.donutWidth * dpr;
  const c = document.createElement("canvas");
  c.width = c.height = size;
  const ctx = c.getContext("2d")!;
  ctx.fillStyle = "#fff";
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, size / 2, 0, Math.PI * 2);
  ctx.fill();
  ctx.lineWidth = w;
  const r = (size - w) / 2 - dpr * 0.5;
  donutArcs(rest.length).forEach(([a0, a1], i) => {
    ctx.strokeStyle = t.status[rest[i] as Status] ?? t.status.no_data;
    ctx.beginPath();
    ctx.arc(size / 2, size / 2, r, ((a0 - 90) * Math.PI) / 180, ((a1 - 90) * Math.PI) / 180);
    ctx.stroke();
  });
  return { width: size, height: size, data: ctx.getImageData(0, 0, size, size).data };
}

function bboxOf(g: GeoJSON.Geometry): [number, number, number, number] {
  let b: [number, number, number, number] = [Infinity, Infinity, -Infinity, -Infinity];
  const walk = (c: unknown): void => {
    if (typeof (c as number[])[0] === "number") {
      const [x, y] = c as number[];
      b = [Math.min(b[0], x), Math.min(b[1], y), Math.max(b[2], x), Math.max(b[3], y)];
    } else (c as unknown[]).forEach(walk);
  };
  walk((g as GeoJSON.Polygon).coordinates);
  return b;
}

function labelHtml(n: NodeData, defs: MetricDef[], selected: string | null, t: Theme): string {
  const statuses = selected ? [statusOf(n, selected)] : defs.map((d) => statusOf(n, d.metric));
  const icon = `<span class="label__icon">${donutSvg(statuses, t.status, 14, 4)}</span>`;
  const head = `<div class="label__name">${icon}${esc(n.name)}</div>`;
  if (n.no_data) return `${head}<div class="label__metric">нет данных</div>`;
  const val = (d: MetricDef) => {
    const m = n.metrics[d.metric];
    const arrow = m && m.trend !== "no_data" ? ` <span class="arrow">${ARROW[m.trend]}</span>` : "";
    return `<span class="st-${m?.status ?? "no_data"}">${formatDelta(d, m?.yoy)}${arrow}</span>`;
  };
  if (selected) {
    const d = defs.find((x) => x.metric === selected)!;
    return `${head}<div class="label__single">${val(d)}</div>`;
  }
  return head + defs.map((d) => `<div class="label__row"><span class="label__metric">${esc(d.short)}</span>${val(d)}</div>`).join("");
}

interface LabelRec { marker: maplibregl.Marker; el: HTMLDivElement; bbox: [number, number, number, number]; area: number }

/** Карта с drill-down по иерархии (hierarchy + geometry + metric_values): полигоны узлов, на листе — точки.
 *  Логика и данные — useMapWidget; настройки — map в dashboard.yaml (neral_core.widgets.SETTINGS). */
export function MapWidget({ config }: WidgetProps) {
  const { screen, background, defs, selected, loading, notice, error, settings, hierarchy, filterPath } = useMapWidget(config);
  const onDrill = hierarchy.go;
  const clusterFrom = settings.cluster_from ?? CLUSTER_FROM;
  const box = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLDivElement>(null);
  const mapRef = useRef<MLMap | null>(null);
  const theme = useRef<Theme | null>(null);
  const labels = useRef<LabelRec[]>([]);
  const byId = useRef(new Map<string, NodeData>());
  const hoverId = useRef<string | null>(null);
  const fitted = useRef<string | null>(null);
  const drill = useRef(onDrill);
  drill.current = onDrill;
  const [ready, setReady] = useState(false);
  const [tip, setTip] = useState<{ node: NodeData; x: number; y: number } | null>(null);

  // ---------------------------------------------------------------- инициализация карты
  useEffect(() => {
    const t = (theme.current = readTheme());
    const map = new maplibregl.Map({
      container: canvas.current!,
      style: {
        version: 8,
        sources: {},
        layers: [{ id: "bg", type: "background", paint: { "background-color": getComputedStyle(document.documentElement).getPropertyValue("--bg-map").trim() } }],
      },
      center: [80, 60],
      zoom: 2,
      minZoom: 1,
      maxZoom: 16,
      // копии мира нужны: без них MapLibre не даёт сместить центр на восток при масштабе всей России
      renderWorldCopies: true,
      dragRotate: false,
      pitchWithRotate: false,
      attributionControl: { compact: true },
    });
    map.touchZoomRotate.disableRotation();
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
    mapRef.current = map;
    if (import.meta.env.DEV) (window as unknown as { __map: MLMap }).__map = map; // отладка в dev

    map.on("styleimagemissing", (e) => {
      const img = drawImage(e.id, t);
      if (img && !map.hasImage(e.id)) map.addImage(e.id, img, { pixelRatio: 2 });
    });

    map.on("load", () => {
      map.addSource("land", { type: "geojson", data: EMPTY, attribution: "© OpenStreetMap contributors" });
      map.addSource("nodes", { type: "geojson", data: EMPTY, promoteId: "node_id" });
      map.addSource("outline", { type: "geojson", data: EMPTY });
      map.addLayer({ id: "land-fill", type: "fill", source: "land", paint: { "fill-color": t.land } });
      map.addLayer({ id: "land-line", type: "line", source: "land", paint: { "line-color": t.landLine, "line-width": 0.6 } });
      map.addLayer({ id: "nodes-fill", type: "fill", source: "nodes", paint: { "fill-color": t.node } });
      map.addLayer({ id: "nodes-line", type: "line", source: "nodes", paint: { "line-color": t.nodeLine, "line-width": 1.2 } });
      map.addLayer({
        id: "nodes-hover", type: "line", source: "nodes",
        paint: { "line-color": t.ink, "line-width": ["case", ["boolean", ["feature-state", "hover"], false], 2, 0] },
      });
      map.addLayer({
        id: "outline-line", type: "line", source: "outline",
        paint: { "line-color": t.outline, "line-width": 1.2, "line-dasharray": [3, 2] },
      });

      const setHover = (id: string | null) => {
        if (hoverId.current) map.setFeatureState({ source: "nodes", id: hoverId.current }, { hover: false });
        hoverId.current = id;
        if (id) map.setFeatureState({ source: "nodes", id }, { hover: true });
      };
      map.on("mousemove", "nodes-fill", (e: MapLayerMouseEvent) => {
        const id = e.features?.[0]?.properties?.node_id as string | undefined;
        const n = id ? byId.current.get(id) : undefined;
        setHover(id ?? null);
        map.getCanvas().style.cursor = n?.has_children ? "pointer" : "";
        setTip(n ? { node: n, x: e.point.x, y: e.point.y } : null);
      });
      map.on("mouseleave", "nodes-fill", () => {
        setHover(null);
        map.getCanvas().style.cursor = "";
        setTip(null);
      });
      map.on("click", "nodes-fill", (e: MapLayerMouseEvent) => {
        const id = e.features?.[0]?.properties?.node_id as string | undefined;
        if (id && byId.current.get(id)?.has_children) drill.current(id);
      });
      map.on("moveend", () => declutter(map));
      map.on("resize", () => declutter(map)); // высота карты меняется вместе с фильтрами
      setReady(true);
    });

    const ro = new ResizeObserver(() => map.resize());
    ro.observe(canvas.current!);
    return () => {
      ro.disconnect();
      map.remove();
    };
  }, []);

  // ---------------------------------------------------------------- подложка
  useEffect(() => {
    if (ready && background) (mapRef.current!.getSource("land") as GeoJSONSource).setData(background);
  }, [ready, background]);

  // ---------------------------------------------------------------- данные экрана и режим KPI
  useEffect(() => {
    const map = mapRef.current;
    const t = theme.current;
    if (!ready || !map || !t || !screen) return;
    setTip(null);
    byId.current = new Map(screen.children.map((c) => [c.id, c]));
    const geo = screen.child_type === "geo";

    // полигоны: в Three KPI Mode нейтральные, в Single KPI Mode — заливка по YoY status (п. 8–9 ТЗ)
    const feats = (screen.geometry?.features ?? []).map((f) => {
      const n = byId.current.get(f.properties.node_id);
      const st = !n || n.no_data ? "no_data" : selected ? statusOf(n, selected) : "none";
      return { ...f, properties: { ...f.properties, st } };
    });
    (map.getSource("nodes") as GeoJSONSource).setData({ type: "FeatureCollection", features: geo ? feats : [] });
    (map.getSource("outline") as GeoJSONSource).setData(screen.outline ? { type: "FeatureCollection", features: [screen.outline] } : EMPTY);
    const hover: ExpressionSpecification = ["boolean", ["feature-state", "hover"], false];
    if (selected) {
      map.setPaintProperty("nodes-fill", "fill-color", [
        "match", ["get", "st"],
        "positive", t.status.positive, "negative", t.status.negative, "neutral", t.status.neutral,
        t.statusSoft.no_data,
      ]);
      map.setPaintProperty("nodes-fill", "fill-opacity", ["case", hover, 0.85, 0.62]);
    } else {
      map.setPaintProperty("nodes-fill", "fill-color", [
        "case", ["==", ["get", "st"], "no_data"], t.statusSoft.no_data, hover, t.nodeHover, t.node,
      ]);
      map.setPaintProperty("nodes-fill", "fill-opacity", 1);
    }

    // точки: бублик из трёх сегментов или одноцветное кольцо (п. 16–17 ТЗ), кластеры при плотности
    for (const id of ["points", "clusters", "cluster-count"]) if (map.getLayer(id)) map.removeLayer(id);
    if (map.getSource("points")) map.removeSource("points");
    if (!geo) {
      const pts = screen.children.filter((c) => c.lat !== null && c.lon !== null);
      map.addSource("points", {
        type: "geojson",
        cluster: pts.length > clusterFrom,
        clusterRadius: 36,
        clusterMaxZoom: 14,
        data: {
          type: "FeatureCollection",
          features: pts.map((c) => ({
            type: "Feature",
            geometry: { type: "Point", coordinates: [c.lon!, c.lat!] },
            properties: {
              node_id: c.id,
              icon: selected ? `ring:${statusOf(c, selected)}` : `donut:${defs.map((d) => statusOf(c, d.metric)).join(":")}`,
            },
          })),
        },
      });
      map.addLayer({
        id: "clusters", type: "circle", source: "points", filter: ["has", "point_count"],
        paint: {
          "circle-color": t.outline, "circle-opacity": 0.85, "circle-stroke-color": "#fff", "circle-stroke-width": 1.5,
          "circle-radius": ["step", ["get", "point_count"], 13, 50, 17, 250, 22, 1000, 28],
        },
      });
      map.addLayer({
        id: "cluster-count", type: "symbol", source: "points", filter: ["has", "point_count"],
        layout: { "icon-image": ["concat", "cnt:", ["get", "point_count_abbreviated"]], "icon-allow-overlap": true },
      });
      map.addLayer({
        id: "points", type: "symbol", source: "points", filter: ["!", ["has", "point_count"]],
        layout: { "icon-image": ["get", "icon"], "icon-allow-overlap": true, "icon-ignore-placement": true },
      });
    }

    // HTML-подписи территорий: три KPI или один выбранный; перекрывающиеся скрываются (п. 33 ТЗ)
    labels.current.forEach((l) => l.marker.remove());
    labels.current = [];
    if (geo) {
      for (const f of feats) {
        const n = byId.current.get(f.properties.node_id);
        if (!n) continue;
        const el = document.createElement("div");
        el.className = `label${n.no_data ? " is-nodata" : ""}`;
        el.innerHTML = labelHtml(n, defs, selected, t);
        el.addEventListener("mousemove", (ev) => {
          const r = box.current!.getBoundingClientRect();
          setTip({ node: n, x: ev.clientX - r.left, y: ev.clientY - r.top });
        });
        el.addEventListener("mouseleave", () => setTip(null));
        el.addEventListener("click", () => n.has_children && drill.current(n.id));
        const b = bboxOf(f.geometry);
        labels.current.push({
          marker: new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat([f.properties.lx, f.properties.ly]).addTo(map),
          el, bbox: b, area: (b[2] - b[0]) * (b[3] - b[1]),
        });
      }
      labels.current.sort((a, b) => b.area - a.area);
    }

    // смена узла — подгоняем вид; смена фильтра или KPI — вид не трогаем
    const key = `${screen.view}|${screen.node.id}`;
    if (fitted.current !== key) {
      fitted.current = key;
      const b = new maplibregl.LngLatBounds();
      // восток — не дальше 180° (хвост Чукотки до 190° ломает подгонку), север — 78° (арктические
      // острова иначе вдвое уменьшают масштаб страны)
      if (geo) feats.forEach((f) => { const x = bboxOf(f.geometry); b.extend([x[0], x[1]]); b.extend([Math.min(x[2], 180), Math.min(x[3], 78)]); });
      else screen.children.forEach((c) => c.lon !== null && c.lat !== null && b.extend([c.lon, c.lat]));
      if (!b.isEmpty()) map.fitBounds(b, { padding: 48, maxZoom: 13, duration: 600 });
    }
    requestAnimationFrame(() => declutter(map));
  }, [ready, screen, selected, defs, clusterFrom]);

  // ---------------------------------------------------------------- hover и клик по точкам
  useEffect(() => {
    const map = mapRef.current;
    if (!ready || !map) return;
    const move = (e: MapLayerMouseEvent) => {
      const id = e.features?.[0]?.properties?.node_id as string | undefined;
      const n = id ? byId.current.get(id) : undefined;
      map.getCanvas().style.cursor = "default";
      setTip(n ? { node: n, x: e.point.x, y: e.point.y } : null);
    };
    const leave = () => { map.getCanvas().style.cursor = ""; setTip(null); };
    const clusterClick = async (e: MapLayerMouseEvent) => {
      const f = e.features?.[0];
      const src = map.getSource("points") as GeoJSONSource | undefined;
      if (!f || !src) return;
      const zoom = await src.getClusterExpansionZoom(f.properties!.cluster_id as number);
      map.easeTo({ center: (f.geometry as GeoJSON.Point).coordinates as [number, number], zoom });
    };
    const clusterEnter = () => { map.getCanvas().style.cursor = "zoom-in"; };
    map.on("mousemove", "points", move);
    map.on("mouseleave", "points", leave);
    map.on("click", "clusters", clusterClick);
    map.on("mouseenter", "clusters", clusterEnter);
    map.on("mouseleave", "clusters", leave);
    return () => {
      map.off("mousemove", "points", move);
      map.off("mouseleave", "points", leave);
      map.off("click", "clusters", clusterClick);
      map.off("mouseenter", "clusters", clusterEnter);
      map.off("mouseleave", "clusters", leave);
    };
  }, [ready]);

  /** Раскладка подписей (п. 33 ТЗ): крупные территории первыми; подпись ставится в свою точку или
   *  сдвигается в ближайшую свободную позицию вокруг неё; если места нет — скрывается (hover остаётся). */
  function declutter(map: MLMap) {
    const W = map.getCanvas().clientWidth;
    const H = map.getCanvas().clientHeight;
    const placed: { l: number; t: number; r: number; b: number }[] = [];
    for (const l of labels.current) {
      // мелкий полигон на экране — подпись получает маркер-бублик (п. 16 ТЗ)
      const p0 = map.project([l.bbox[0], l.bbox[1]]);
      const p1 = map.project([l.bbox[2], l.bbox[3]]);
      l.el.classList.toggle("is-small", Math.abs(p1.x - p0.x) < 60 && Math.abs(p1.y - p0.y) < 60);
      const w = l.el.offsetWidth;
      const h = l.el.offsetHeight;
      const p = map.project(l.marker.getLngLat());
      const dx = w / 2 + 6;
      const dy = h / 2 + 6;
      const cands: [number, number][] = [[0, 0], [0, -dy], [0, dy], [dx, 0], [-dx, 0], [dx, -dy], [-dx, -dy], [dx, dy], [-dx, dy],
        [0, -2 * dy], [0, 2 * dy], [2 * dx, 0], [-2 * dx, 0]];
      const pos = cands.find(([ox, oy]) => {
        const r = { l: p.x + ox - w / 2, t: p.y + oy - h / 2, r: p.x + ox + w / 2, b: p.y + oy + h / 2 };
        if (r.l < 4 || r.t < 4 || r.r > W - 4 || r.b > H - 4) return false;
        return !placed.some((q) => r.l < q.r + 3 && r.r > q.l - 3 && r.t < q.b + 3 && r.b > q.t - 3);
      });
      l.el.classList.toggle("is-hidden", !pos);
      if (pos) {
        l.marker.setOffset(pos);
        placed.push({ l: p.x + pos[0] - w / 2, t: p.y + pos[1] - h / 2, r: p.x + pos[0] + w / 2, b: p.y + pos[1] + h / 2 });
      }
    }
  }

  const statusLegend: [Status, string][] = [["positive", "лучше прошлого года"], ["neutral", "на уровне"], ["negative", "хуже прошлого года"], ["no_data", "нет данных"]];
  const t = theme.current;
  const allLabel = settings.filter_path_all ?? "";
  return (
    <section className="mapblock" data-widget="map">
      <div className="mapbar">
        {screen ? <Breadcrumb path={screen.path} onGo={onDrill} /> : <span />}
        <div className="product-path" title={filterPath.join(" › ")}>
          {filterPath.length > 0
            ? filterPath.map((p, i) => <span key={i}>{i > 0 && " › "}{i === filterPath.length - 1 ? <b>{p}</b> : p}</span>)
            : allLabel}
        </div>
      </div>
      {error && <div className="error">{error}</div>}
    <div className="map" ref={box}>
      <div className="map__canvas" ref={canvas} />
      {loading && <div className="map__overlay"><div className="spinner" /></div>}
      {notice && <div className="map__notice">{notice}</div>}
      {t && (
        <div className="map__legend">
          {selected ? (
            <>
              <b>{defs.find((d) => d.metric === selected)?.metric_name}: цвет — YoY</b>
              {statusLegend.map(([s, l]) => (
                <div className="legend__row" key={s}><span className="legend__sw" style={{ background: t.status[s] }} />{l}</div>
              ))}
            </>
          ) : (
            <>
              <b>Три KPI: цвет — YoY, стрелка — тренд</b>
              <div className="legend__row">
                <span dangerouslySetInnerHTML={{ __html: donutSvg(["positive", "neutral", "negative"], t.status, 16, 4) }} />
                {defs.map((d) => d.short).join(" · ")}
              </div>
            </>
          )}
          {screen?.child_type === "outlet" && <div className="legend__row">Точки: наведите для деталей, кластер — приблизить</div>}
        </div>
      )}
      {tip && box.current && (
        <Tooltip node={tip.node} defs={defs} x={tip.x} y={tip.y} showManager={!!settings.tooltip_manager}
                 showValues={!!settings.tooltip_values}
                 bounds={{ width: box.current.clientWidth, height: box.current.clientHeight }} />
      )}
    </div>
    </section>
  );
}
