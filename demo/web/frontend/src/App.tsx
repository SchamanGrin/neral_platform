import { Suspense, useEffect, useMemo, useState } from "react";
import { fetchScenarios, scenarioApi, type FilterOptions, type Meta, type ScenarioCard, type WidgetConfig } from "./api";
import { applyCustomization } from "./platform/customize";
import { DashboardProvider, useDashboard } from "./platform/context";
import { resolveWidget } from "./widgets/registry";
import type { WidgetEntry } from "./widgets/types";

/** Маршрут: / — список сценариев платформы, /<slug>/ — дашборд сценария. */
export function App() {
  const slug = decodeURIComponent(window.location.pathname.split("/").filter(Boolean)[0] ?? "");
  return slug ? <ScenarioApp slug={slug} /> : <Landing />;
}

// ---------------------------------------------------------------- список сценариев

function Landing() {
  const [items, setItems] = useState<ScenarioCard[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    document.title = "Neral demo";
    fetchScenarios().then(setItems).catch((e) => setError(String(e)));
  }, []);
  return (
    <div className="landing">
      <h1 className="landing__title">Демосценарии</h1>
      <p className="landing__note">Все данные синтетические и созданы для демонстрации.</p>
      {error && <div className="error">Ошибка загрузки: {error}</div>}
      {items && items.length === 0 && <div className="landing__empty">Нет развёрнутых сценариев: neral build &lt;id&gt;</div>}
      <div className="landing__grid">
        {items?.map((s) => (
          <div key={s.id} className="landing__card" data-part="scenario-card" data-scenario-id={s.id}>
            <a className="landing__link" href={`/${s.slug}/`}>
              <div className="landing__name">{s.dashboard_title ?? s.title}</div>
              <div className="landing__desc">{s.title}</div>
              {s.views && <div className="landing__views">{s.views.join(" · ")}</div>}
              <div className="landing__meta">
                /{s.slug}/ · v{s.version} · собран {new Date(s.built_at).toLocaleString("ru-RU")}
                {s.status === "failed" && <span className="landing__warn"> · последняя сборка не прошла проверки</span>}
              </div>
            </a>
          </div>
        ))}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- дашборд сценария

function ScenarioApp({ slug }: { slug: string }) {
  const api = useMemo(() => scenarioApi(slug), [slug]);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [options, setOptions] = useState<FilterOptions | null>(null);
  const [background, setBackground] = useState<GeoJSON.FeatureCollection | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    // тема применяется до первой отрисовки: карта читает CSS-переменные один раз при создании
    Promise.all([api.meta(), api.filters()])
      .then(async ([m, o]) => {
        await applyCustomization(m.id, api);
        document.title = `${m.title} — демо`;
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
  const widgets = viewDef.widgets.map((w, i) => ({ w, i, entry: resolveWidget(meta.id, w.type) }));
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
  return <Suspense fallback={<div className="spinner" />}><C config={config} /></Suspense>;
}
