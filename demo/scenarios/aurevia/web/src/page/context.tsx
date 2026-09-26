// Контекст страницы сценария: view, узел иерархии, период, фильтры, выбранная метрика — общее состояние,
// которое одни виджеты пишут (карта, фильтры, карточки), а все читают. Один запрос экрана на изменение контекста.
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { FilterOptions, Filters, Meta, MetricDef, Period, Screen, ScenarioApi, ViewDef, ViewId } from "../api";

export interface Dashboard {
  api: ScenarioApi;
  meta: Meta;
  options: FilterOptions;
  background: GeoJSON.FeatureCollection | null;
  view: ViewId;
  viewDef: ViewDef;
  /** Метрики текущего view в порядке dashboard.yaml. */
  defs: MetricDef[];
  node: string;
  period: Period;
  filters: Filters;
  selected: string | null;
  /** Экран текущего view; null, пока грузится первый экран view. */
  screen: Screen | null;
  loading: boolean;
  error: string | null;
  notice: string | null;
  setView: (v: ViewId) => void;
  setNode: (id: string) => void;
  setPeriod: (p: Period) => void;
  setFilters: (f: Filters) => void;
  setSelected: (metric: string | null) => void;
}

const Ctx = createContext<Dashboard | null>(null);

export function useDashboard(): Dashboard {
  const d = useContext(Ctx);
  if (!d) throw new Error("useDashboard вне DashboardProvider");
  return d;
}

interface Props {
  api: ScenarioApi;
  meta: Meta;
  options: FilterOptions;
  background: GeoJSON.FeatureCollection | null;
  children: ReactNode;
}

export function DashboardProvider({ api, meta, options, background, children }: Props) {
  const firstView = Object.keys(meta.views)[0];
  const [view, setViewState] = useState<ViewId>(firstView);
  const [node, setNode] = useState(meta.views[firstView].root);
  const [period, setPeriod] = useState<Period>({ type: meta.periods[0], month: meta.period.max_month });
  const [filters, setFilters] = useState<Filters>({});
  const [selected, setSelected] = useState<string | null>(null);
  const [screen, setScreen] = useState<Screen | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimer = useRef<number>(undefined);
  const viewDef = meta.views[view];

  // любое изменение контекста: loading → пересчёт KPI и карты; география и выбранный KPI сохраняются (п. 29 ТЗ)
  useEffect(() => {
    const ctl = new AbortController();
    setLoading(true);
    api.screen(view, node, period, filters, ctl.signal)
      .then((s) => {
        setScreen(s);
        setError(null);
        setLoading(false);
        if (s.adjusted) {
          // в выбранном узле нет данных по фильтру — поднялись к ближайшему родителю с данными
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
  }, [api, view, node, period, filters]);

  const defs = useMemo(
    () => viewDef.metrics.map((m) => meta.metrics.find((d) => d.metric === m)!),
    [meta, viewDef],
  );

  // смена view: у views свои метрики и иерархии — выбранный KPI сбрасывается, узел — корень, фильтры, которых
  // нет в новом view, уходят (п. 36 ТЗ)
  const setView = (v: ViewId) => {
    if (v === view) return;
    const allowed = new Set(meta.views[v].filters);
    setViewState(v);
    setNode(meta.views[v].root);
    setSelected(null);
    setFilters((f) => Object.fromEntries(Object.entries(f).filter(([k]) => allowed.has(k))));
  };

  const value: Dashboard = {
    api, meta, options, background, view, viewDef, defs, node, period, filters, selected,
    screen: screen?.view === view ? screen : null,
    loading, error, notice, setView, setNode, setPeriod, setFilters, setSelected,
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
