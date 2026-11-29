// Браузерные тесты платформы: общие (core/e2e/specs) по всем сценариям из scenarios/ и свои тесты сценариев
// (scenarios/<id>/tests/e2e). Эталонные скриншоты — scenarios/<id>/tests/visual/<view>.png; отсутствующий эталон
// записывается при первом прогоне, изменённый — только по --update-snapshots.
import path from "node:path";
import { defineConfig } from "@playwright/test";

const REPO = path.resolve(__dirname, "../..");
const RESULTS = path.join(__dirname, "results");

export default defineConfig({
  testDir: REPO,
  testMatch: ["core/e2e/specs/**/*.spec.ts", "scenarios/*/tests/e2e/**/*.spec.ts"],
  testIgnore: ["**/_template/**", "**/node_modules/**"],
  snapshotPathTemplate: "{testDir}/scenarios/{arg}{ext}",
  outputDir: path.join(RESULTS, "artifacts"),
  reporter: [["list"], ["html", { outputFolder: path.join(RESULTS, "report"), open: "never" }]],
  updateSnapshots: "missing",
  workers: 1, // сервер слабый, карта тяжёлая: параллельные браузеры дают ложные таймауты
  timeout: 120_000,
  expect: { timeout: 30_000, toHaveScreenshot: { maxDiffPixelRatio: 0.01, animations: "disabled", caret: "hide" } },
  use: {
    baseURL: process.env.BASE_URL ?? "http://localhost:8080",
    viewport: { width: 1440, height: 900 },
    locale: "ru-RU",
    timezoneId: "Europe/Moscow",
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
});
