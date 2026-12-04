// Платформенный конфиг сборки frontend BI (образ neral-lab/bi-builder, lab.sh bi-deploy). Решение своего
// vite config не приносит — платформа фиксирует base, плагин React, точки входа и запрет sourcemap.
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  base: "/bi/",
  build: { outDir: "/out", sourcemap: false, target: "es2022" },
});
