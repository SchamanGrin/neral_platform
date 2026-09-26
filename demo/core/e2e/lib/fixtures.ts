// Общие фикстуры и шаги браузерных тестов. Тесты сценариев (scenarios/<id>/tests/e2e/*.spec.ts) импортируют
// test и expect отсюда, а не из @playwright/test: так они получают те же проверки консоли и помощники.
import { test as base, expect, type Page } from "@playwright/test";
import type { ScenarioDef } from "./scenarios";

export { expect };
export * from "./scenarios";

/** page собирает ошибки консоли и исключения страницы; тест падает, если они были. */
export const test = base.extend<{ page: Page }>({
  page: async ({ page }, use, testInfo) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(`исключение: ${e.message}`));
    page.on("console", (m) => { if (m.type() === "error") errors.push(`console.error: ${m.text()}`); });
    await use(page);
    if (testInfo.status === testInfo.expectedStatus) expect(errors, "ошибки в консоли браузера").toEqual([]);
  },
});

/** Развёрнут ли сценарий (есть в реестре с собранной версией). */
export async function isDeployed(page: Page, s: ScenarioDef): Promise<boolean> {
  const r = await page.request.get("/api/scenarios");
  const list = (await r.json()) as { id: string }[];
  return list.some((x) => x.id === s.id);
}

/** Страница сценария открыта платформой: тема применена (data-scenario), заголовок вкладки — название из
 *  dashboard.yaml, сеть затихла. Что внутри страницы — дело сценария (его tests/e2e). */
export async function openScenario(page: Page, s: ScenarioDef) {
  await page.goto(`/${s.slug}/`);
  await expect(page.locator("html")).toHaveAttribute("data-scenario", s.id);
  await expect(page).toHaveTitle(`${s.dashboard.title} — демо`);
  await page.waitForLoadState("networkidle");
}
