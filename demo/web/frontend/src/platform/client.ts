// Клиент API сценария — всё, чем страница сценария связана с платформой: конфиг (dashboard.yaml собранной версии),
// функции витрины из scenario.yaml → api и файлы, выгруженные hooks.export. Ошибка ответа — исключение с текстом
// сервера (422 — неверные параметры, 504 — тайм-аут функции).

export interface ScenarioClient {
  id: string;
  slug: string;
  /** dashboard.yaml в версии собранных данных. */
  config<T = Record<string, unknown>>(): Promise<T>;
  /** Функция витрины <name>(p jsonb) → json: параметры — объектом, как объявлены в scenario.yaml → api. */
  fn<T>(name: string, params?: Record<string, unknown>, signal?: AbortSignal): Promise<T>;
  /** JSON-файл из выгрузки hooks.export (например, геометрия карты). */
  file<T>(path: string, signal?: AbortSignal): Promise<T>;
}

/** Пропсы страницы сценария: default-экспорт scenarios/<id>/web/index.tsx. */
export interface ScenarioProps {
  client: ScenarioClient;
}

async function json<T>(r: Response): Promise<T> {
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return (await r.json()) as T;
}

export function scenarioClient(id: string, slug: string): ScenarioClient {
  const base = `/api/${encodeURIComponent(slug)}`;
  return {
    id,
    slug,
    config: () => fetch(`${base}/config`).then(json),
    fn: (name, params = {}, signal) =>
      fetch(`${base}/fn/${encodeURIComponent(name)}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(params), signal,
      }).then(json),
    file: (path, signal) => fetch(`${base}/files/${path}`, { signal }).then(json),
  } as ScenarioClient;
}

/** Файлы кастомизации без пересборки web: scenarios/<id>/web/theme.json и overrides.css. */
export const webFile = (slug: string, path: string) => `/api/${encodeURIComponent(slug)}/web/${path}`;
