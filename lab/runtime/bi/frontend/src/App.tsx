import { useEffect, useState } from "react";
// Нейтральный технический пример BI: проверка подключения к ClickHouse (SELECT 1). Не решение кейса.
// API — тот же origin, префикс /bi/api (совпадает с base vite и маршрутом Caddy).

interface Ping {
  ok: boolean;
  value: number | null;
  error: string | null;
}

export function App() {
  const [state, setState] = useState<Ping | null>(null);
  useEffect(() => {
    const ctrl = new AbortController();
    fetch("/bi/api/ping", { signal: ctrl.signal })
      .then((r) => r.json() as Promise<Ping>)
      .then(setState)
      .catch((e: Error) => setState({ ok: false, value: null, error: e.name }));
    return () => ctrl.abort();
  }, []);

  return (
    <main style={{ fontFamily: "system-ui, sans-serif", padding: 24 }}>
      <h1>BI Lab — технический пример</h1>
      <p>Проверка подключения к ClickHouse: <code>SELECT 1</code>.</p>
      {!state && <p>Запрос…</p>}
      {state?.ok && <p data-testid="ok">Подключение работает, результат: {state.value}</p>}
      {state && !state.ok && (
        <p data-testid="fail" role="alert">
          База недоступна ({state.error ?? "неизвестно"}). Секреты в ответе нет.
        </p>
      )}
    </main>
  );
}
