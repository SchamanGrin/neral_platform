import { lazy, Suspense, useEffect, useState, type ComponentType } from "react";
import { scenarioClient, type ScenarioClient, type ScenarioProps } from "./platform/client";
import { applyCustomization } from "./platform/customize";

/** Карточка сценария из реестра платформы (/api/scenarios). */
interface ScenarioCard {
  id: string;
  slug: string;
  title: string;
  version: string;
  status: "building" | "ready" | "failed";
  built_at: string;
  dashboard_title?: string;
  note?: string | null;
  views?: string[];
  unavailable?: boolean;
}

const fetchScenarios = (): Promise<ScenarioCard[]> =>
  fetch("/api/scenarios").then(async (r) => {
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  });

/** Маршрут: / — список сценариев платформы, /<slug>/ — страница сценария. */
export function App() {
  const slug = decodeURIComponent(window.location.pathname.split("/").filter(Boolean)[0] ?? "");
  return slug ? <ScenarioHost slug={slug} /> : <Landing />;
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

// ---------------------------------------------------------------- страница сценария

// Страница сценария — default-экспорт scenarios/<id>/web/index.tsx; собирается вместе с фронтендом отдельным
// ленивым чанком: в бандл другого сценария его код не попадает.
type PageModule = { default: ComponentType<ScenarioProps> };
const PAGES = import.meta.glob("@scenarios/*/web/index.tsx") as Record<string, () => Promise<PageModule>>;
const pageLoader = (id: string) => Object.entries(PAGES).find(([k]) => k.endsWith(`/${id}/web/index.tsx`))?.[1];

function ScenarioHost({ slug }: { slug: string }) {
  const [ready, setReady] = useState<{ client: ScenarioClient; Page: ComponentType<ScenarioProps> } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchScenarios()
      .then(async (list) => {
        const card = list.find((s) => s.slug === slug);
        if (!card) throw new Error(`Нет развёрнутого сценария «${slug}»`);
        const load = pageLoader(card.id);
        if (!load) throw new Error(`У сценария ${card.id} нет страницы: scenarios/${card.id}/web/index.tsx`);
        // тема применяется до первой отрисовки страницы: карта читает CSS-переменные один раз при создании
        await applyCustomization(card.id, slug);
        document.title = `${card.dashboard_title ?? card.title} — демо`;
        setReady({ client: scenarioClient(card.id, slug), Page: lazy(load) });
      })
      .catch((e) => setError(String(e)));
  }, [slug]);

  if (error) return <div className="app"><div className="error" style={{ marginTop: 24 }}>Ошибка загрузки: {error}</div></div>;
  if (!ready) return <div className="app"><div className="spinner" style={{ margin: "40vh auto" }} /></div>;
  const { client, Page } = ready;
  return (
    <Suspense fallback={<div className="app"><div className="spinner" style={{ margin: "40vh auto" }} /></div>}>
      <Page client={client} />
    </Suspense>
  );
}
