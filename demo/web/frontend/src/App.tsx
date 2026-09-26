import { useEffect, useMemo, useRef, useState } from "react";
import {
  fetchBackground, fetchFilters, fetchMeta, fetchScreen,
  type FilterOptions, type Filters as F, type Meta, type Period, type Screen, type ViewId,
} from "./api";
import { Breadcrumb } from "./components/Breadcrumb";
import { Filters, PeriodControl } from "./components/Filters";
import { KpiCards } from "./components/KpiCards";
import { MapView } from "./components/MapView";

const VIEWS: [ViewId, string][] = [["cd", "Commercial Director"], ["ce", "Commercial Excellence"]];
const NO_FILTERS: F = { brand: null, category: null, subcategory_key: null, sku: null, channel: null, retailer: null };

export function App() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [options, setOptions] = useState<FilterOptions | null>(null);
  const [background, setBackground] = useState<GeoJSON.FeatureCollection | null>(null);
  const [view, setView] = useState<ViewId>("cd");
  const [node, setNode] = useState("cd");
  const [period, setPeriod] = useState<Period | null>(null);
  const [filters, setFilters] = useState<F>(NO_FILTERS);
  const [selected, setSelected] = useState<string | null>(null);
  const [screen, setScreen] = useState<Screen | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimer = useRef<number>(undefined);

  useEffect(() => {
    Promise.all([fetchMeta(), fetchFilters()])
      .then(([m, o]) => {
        setMeta(m);
        setOptions(o);
        setPeriod({ type: "month", month: m.period.max_month });
      })
      .catch((e) => setError(String(e)));
    fetchBackground().then(setBackground).catch(() => undefined); // подложка не критична
  }, []);

  // любое изменение контекста: loading → пересчёт KPI и карты; география и выбранный KPI сохраняются (п. 29)
  useEffect(() => {
    if (!meta || !period) return;
    const ctl = new AbortController();
    setLoading(true);
    fetchScreen(view, node, period, filters, ctl.signal)
      .then((s) => {
        setScreen(s);
        setError(null);
        setLoading(false);
        if (s.adjusted) {
          // в выбранной географии нет данных по фильтру — поднялись к ближайшему родителю с данными
          setNode(s.node.id);
          setNotice(`Нет данных по фильтру на уровне ниже — показан уровень «${s.node.name}»`);
          window.clearTimeout(noticeTimer.current);
          noticeTimer.current = window.setTimeout(() => setNotice(null), 5000);
        }
      })
      .catch((e) => {
        if (ctl.signal.aborted) return;
        setError(String(e));
        setLoading(false);
      });
    return () => ctl.abort();
  }, [meta, view, node, period, filters]);

  const defs = useMemo(
    () => (meta ? meta.views[view].metrics.map((m) => meta.metrics.find((d) => d.metric === m)!) : []),
    [meta, view],
  );

  // п. 36: KPI различаются — выбранный сбрасывается; иерархии различаются — корень; CE-фильтры продукта уходят
  const switchView = (v: ViewId) => {
    if (v === view || !meta) return;
    setView(v);
    setNode(meta.views[v].root);
    setSelected(null);
    if (v === "cd") setFilters((f) => ({ ...f, subcategory_key: null, sku: null }));
  };

  const productPath = useMemo(() => {
    if (!options) return null;
    const p = options.products;
    const parts: string[] = [];
    if (filters.category) parts.push(filters.category);
    if (filters.subcategory_key) parts.push(p.find((x) => x.subcategory_key === filters.subcategory_key)?.subcategory ?? "");
    if (filters.sku) parts.push(p.find((x) => x.sku_id === filters.sku)?.sku_name ?? filters.sku);
    return parts;
  }, [options, filters]);

  if (error && !screen) return <div className="app"><div className="error" style={{ marginTop: 24 }}>Ошибка загрузки: {error}</div></div>;

  return (
    <div className="app">
      <header className="header">
        <div className="brand">
          <span className="brand__name">{meta?.brand ?? "Ауревия"}</span>
          <span className="brand__note">демо-данные синтетические</span>
        </div>
        {meta && period && <PeriodControl meta={meta} period={period} onPeriod={setPeriod} />}
        <div className="segmented" role="group" aria-label="Роль">
          {VIEWS.map(([v, l]) => (
            <button key={v} aria-pressed={view === v} onClick={() => switchView(v)}>{l}</button>
          ))}
        </div>
      </header>

      {options && <Filters view={view} options={options} filters={filters} onFilters={setFilters} />}

      <KpiCards defs={defs} metrics={screen?.view === view ? screen.node.metrics : undefined} selected={selected}
                loading={loading} onSelect={(m) => setSelected((s) => (s === m ? null : m))} />

      <section className="mapblock">
        <div className="mapbar">
          {screen ? <Breadcrumb path={screen.path} onGo={setNode} /> : <span />}
          <div className="product-path" title={productPath?.join(" › ")}>
            {productPath && productPath.length > 0
              ? productPath.map((p, i) => <span key={i}>{i > 0 && " › "}{i === productPath.length - 1 ? <b>{p}</b> : p}</span>)
              : "Все категории"}
          </div>
        </div>
        {error && <div className="error">{error}</div>}
        <MapView screen={screen?.view === view ? screen : null} background={background} view={view} defs={defs}
                 selected={selected} loading={loading} notice={notice} onDrill={setNode} />
      </section>
    </div>
  );
}
