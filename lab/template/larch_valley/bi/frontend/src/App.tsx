import { useEffect, useState } from "react";

// Starter задания Larch Valley: проверяет, что цепочка «репозиторий → деплой → сайт» работает.
// Это не решение кейса — маркер сборки и результат SELECT 1 из платформенного BI. Свой анализ и
// визуализацию добавляйте сюда; API вызывается тем же origin с префиксом /bi (так собран base).

interface Ping {
  ok: boolean;
  value: number | null;
  error: string | null;
  starter: string;
}

export function App() {
  const [ping, setPing] = useState<Ping | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetch("/bi/api/ping", { signal: controller.signal })
      .then((response) => response.json() as Promise<Ping>)
      .then(setPing)
      .catch((error: Error) => {
        setPing({ ok: false, value: null, error: error.name, starter: "unknown" });
      });
    return () => controller.abort();
  }, []);

  return (
    <main style={{ fontFamily: "system-ui, sans-serif", padding: 24 }}>
      <h1>Larch Valley — starter решения</h1>
      <p>
        Маркер сборки: <code data-testid="starter">larch-valley-starter-1</code>
      </p>
      <p>
        Подключение к ClickHouse проверяется запросом <code>SELECT 1</code>.
      </p>
      {!ping && <p>Запрос…</p>}
      {ping?.ok && <p data-testid="ok">База отвечает: {ping.value}</p>}
      {ping && !ping.ok && (
        <p data-testid="fail" role="alert">
          База недоступна ({ping.error ?? "неизвестно"}). Секретов в ответе нет.
        </p>
      )}
      <p>Дальше здесь ваш анализ: витрины, расчёты и выводы по источникам и выручке курорта.</p>
    </main>
  );
}
