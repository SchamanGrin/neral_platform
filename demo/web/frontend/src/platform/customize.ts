// Кастомизация сценария без пересборки web: токены темы из scenarios/<id>/web/theme.json → CSS-переменные на <html>;
// scenarios/<id>/web/overrides.css — в каскадный слой scenario (побеждает слои platform и page без !important). Оба
// файла необязательны. Ставится до отрисовки страницы сценария: карта читает CSS-переменные один раз при создании.
import { webFile } from "./client";

/** Токены в формате W3C DTCG ({"status": {"positive": {"$value": "#1f9d6b"}}}) или плоские
 *  ({"status-positive": "#1f9d6b"}) → {"--status-positive": "#1f9d6b"}. Ключи на «$» (кроме $value) — служебные. */
export function flattenTokens(tokens: Record<string, unknown>, prefix = ""): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(tokens)) {
    if (k.startsWith("$")) continue;
    const name = prefix ? `${prefix}-${k}` : k;
    if (v && typeof v === "object" && "$value" in (v as Record<string, unknown>)) {
      out[`--${name}`] = String((v as Record<string, unknown>).$value);
    } else if (v && typeof v === "object") {
      Object.assign(out, flattenTokens(v as Record<string, unknown>, name));
    } else if (typeof v === "string" || typeof v === "number") {
      out[`--${name}`] = String(v);
    }
  }
  return out;
}

export async function applyCustomization(scenarioId: string, slug: string): Promise<void> {
  const root = document.documentElement;
  root.dataset.scenario = scenarioId;
  const theme = await fetch(webFile(slug, "theme.json")).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  if (theme) for (const [k, v] of Object.entries(flattenTokens(theme))) root.style.setProperty(k, v);
  const style = document.createElement("style");
  style.dataset.scenarioOverrides = scenarioId;
  style.textContent = `@import url("${webFile(slug, "overrides.css")}") layer(scenario);`;
  document.head.appendChild(style);
}
