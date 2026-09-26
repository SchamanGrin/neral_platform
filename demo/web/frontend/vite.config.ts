import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// В dev запросы /api уходят на локальный API (uvicorn), в контейнере статику и API отдаёт один сервис.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5180,
    proxy: { "/api": process.env.NERAL_API ?? "http://localhost:8091" },
  },
});
