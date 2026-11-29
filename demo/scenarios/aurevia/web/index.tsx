// Страница Ауревии для платформы: default-экспорт получает клиент API сценария (конфиг, функции витрины, файлы
// выгрузки) и рисует дашборд — контекст, виджеты и их раскладку по dashboard.yaml.
import { useEffect, useMemo, useState } from "react";
import type { ScenarioProps } from "@platform";
import { aureviaApi, type FilterOptions, type Meta, type WidgetConfig } from "./src/api";
import { DashboardProvider, useDashboard } from "./src/page/context";
import { resolveWidget } from "./src/widgets/registry";
import type { WidgetEntry } from "./src/widgets/types";
import "./src/styles.css";

export default function AureviaPage({ client }: ScenarioProps) {
  const api = useMemo(() => aureviaApi(client), [client]);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [options, setOptions] = useState<FilterOptions | null>(null);
  const [background, setBackground] = useState<GeoJSON.FeatureCollection | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    Promise.all([api.meta(), api.filters()])
      .then(([m, o]) => {
        setOptions(o);
        setMeta(m);
        // подложка нужна только странице с картой и не критична
        if (Object.values(m.views).some((v) => v.widgets.some((w) => w.type === "map"))) {
          api.background().then(setBackground).catch(() => undefined);
        }
      })
      .catch((e) => setError(String(e)));
  }, [api]);

  if (error) return <div className="app"><div className="error" style={{ marginTop: 24 }}>Ошибка загрузки: {error}</div></div>;
  if (!meta || !options) return <div className="app"><div className="spinner" style={{ margin: "40vh auto" }} /></div>;
  return (
    <DashboardProvider api={api} meta={meta} options={options} background={background}>
      <Page />
    </DashboardProvider>
  );
}

/** Страница view: шапка (название, виджеты шапки, переключатель views) и виджеты из dashboard.yaml по порядку. */
function Page() {
  const { meta, view, viewDef, setView, screen, error } = useDashboard();
  const widgets = viewDef.widgets.map((w, i) => ({ w, i, entry: resolveWidget(w.type) }));
  const header = widgets.filter((x) => x.entry?.placement === "header");
  const main = widgets.filter((x) => x.entry?.placement !== "header");
  const views = Object.entries(meta.views);
  return (
    <div className="app" data-view={view}>
      <header className="header">
        <div className="brand">
          <a className="brand__home" href="/" title="Все демосценарии">‹</a>
          <span className="brand__name">{meta.title}</span>
          {meta.note && <span className="brand__note">{meta.note}</span>}
        </div>
        {header.map(({ w, i, entry }) => <WidgetSlot key={`${i}-${w.type}`} config={w} entry={entry} />)}
        {views.length > 1 ? (
          <div className="segmented" role="group" aria-label="Роль">
            {views.map(([v, d]) => (
              <button key={v} aria-pressed={view === v} onClick={() => setView(v)}>{d.label}</button>
            ))}
          </div>
        ) : <span />}
      </header>
      {error && !screen && <div className="error">Ошибка загрузки: {error}</div>}
      {/* ключ по позиции и типу: такой же виджет в соседнем view не пересоздаётся (карта сохраняет экземпляр) */}
      {main.map(({ w, i, entry }) => <WidgetSlot key={`${i}-${w.type}`} config={w} entry={entry} />)}
    </div>
  );
}

function WidgetSlot({ config, entry }: { config: WidgetConfig; entry: WidgetEntry | null }) {
  if (!entry) return <div className="error">Нет виджета «{config.type}»</div>;
  const C = entry.component;
  return <C config={config} />;
}
