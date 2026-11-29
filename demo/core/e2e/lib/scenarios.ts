// Сценарии для тестов — из файлов репозитория (scenarios/<id>/scenario.yaml, dashboard.yaml, web/theme.json):
// список тестов известен до запуска браузера. Развёрнут ли сценарий, тест проверяет по реестру через API.
import fs from "node:fs";
import path from "node:path";
import { parse } from "yaml";

export const REPO = path.resolve(__dirname, "../../..");

export interface WidgetDef { type: string; [k: string]: unknown }
/** Раздел страницы из dashboard.yaml — как его описывает сценарий (у Ауревии: метрики, фильтры, виджеты). */
export interface ViewDef { label: string; hierarchy: string; metrics: string[]; filters?: string[]; widgets: WidgetDef[] }
export interface ScenarioDef {
  id: string;
  slug: string;
  dir: string;
  dashboard: { title: string; note?: string; views: Record<string, ViewDef> };
  /** CSS-переменные темы сценария: {"--accent": "#1b7f5a"} */
  theme: Record<string, string>;
}

/** Токены W3C DTCG или плоские → CSS-переменные (как web/frontend/src/platform/customize.ts). */
export function flattenTokens(tokens: Record<string, unknown>, prefix = ""): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(tokens)) {
    if (k.startsWith("$")) continue;
    const name = prefix ? `${prefix}-${k}` : k;
    if (v && typeof v === "object" && "$value" in v) out[`--${name}`] = String((v as { $value: unknown }).$value);
    else if (v && typeof v === "object") Object.assign(out, flattenTokens(v as Record<string, unknown>, name));
    else if (typeof v === "string" || typeof v === "number") out[`--${name}`] = String(v);
  }
  return out;
}

export function scenarios(): ScenarioDef[] {
  const root = path.join(REPO, "scenarios");
  return fs.readdirSync(root)
    .filter((d) => !d.startsWith("_") && fs.existsSync(path.join(root, d, "scenario.yaml")))
    .sort()
    .map((d) => {
      const dir = path.join(root, d);
      const manifest = parse(fs.readFileSync(path.join(dir, "scenario.yaml"), "utf8"));
      const themeFile = path.join(dir, "web", "theme.json");
      return {
        id: manifest.id,
        slug: manifest.slug ?? String(manifest.id).replace(/_/g, "-"),
        dir,
        dashboard: parse(fs.readFileSync(path.join(dir, "dashboard.yaml"), "utf8")),
        theme: fs.existsSync(themeFile) ? flattenTokens(JSON.parse(fs.readFileSync(themeFile, "utf8"))) : {},
      };
    });
}
