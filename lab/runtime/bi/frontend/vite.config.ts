import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// BI публикуется Caddy только по префиксу /bi/ (отдельный origin для недоверенного BI — контракт
// в lab/runtime/README.md). base задаёт префикс для assets и входа; API фронтенд вызывает с того же
// origin по абсолютному пути /bi/api/… — Caddy снимает префикс до сервиса.
export default defineConfig({
  plugins: [react()],
  base: "/bi/",
  build: { outDir: "dist", sourcemap: false },
});
