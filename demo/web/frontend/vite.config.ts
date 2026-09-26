import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Страницы сценариев (scenarios/<id>/web/index.tsx) собираются вместе с фронтендом отдельными ленивыми чанками.
// @platform — публичный API платформы для них; зависимости (react, maplibre-gl, …) — один экземпляр из
// node_modules фронтенда, хотя файлы сценариев лежат вне его каталога. В образе scenarios копируется рядом.
const scenarios = fileURLToPath(new URL(process.env.NERAL_SCENARIOS_DIR ?? "../../scenarios", import.meta.url));

// В dev запросы /api уходят на локальный API (uvicorn), в контейнере статику и API отдаёт один сервис.
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@scenarios": scenarios,
      "@platform": fileURLToPath(new URL("./src/platform/index.ts", import.meta.url)),
    },
    dedupe: ["react", "react-dom", "maplibre-gl", "supercluster"],
  },
  server: {
    port: 5180,
    proxy: { "/api": process.env.NERAL_API ?? "http://localhost:8091" },
    fs: { allow: [".", scenarios] },
  },
});
