// Общие фикстуры и шаги браузерных тестов. Тесты сценариев (scenarios/<id>/tests/e2e/*.spec.ts) импортируют
// test и expect отсюда, а не из @playwright/test: так они получают те же проверки консоли и помощники.
import { test as base, expect, type Locator, type Page } from "@playwright/test";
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

/** Страница загрузилась и перестала грузить данные: нет скелетонов, спиннеров, затемнения карты, сеть затихла. */
export async function waitReady(page: Page) {
  await expect(page.locator(".skeleton")).toHaveCount(0);
  await expect(page.locator(".spinner")).toHaveCount(0);
  await expect(page.locator(".map__overlay")).toHaveCount(0);
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(800); // подгонка карты к узлу — анимация 600 мс
}

export async function openScenario(page: Page, s: ScenarioDef) {
  await page.goto(`/${s.slug}/`);
  await expect(page.locator(".brand__name")).toHaveText(s.dashboard.title);
  await waitReady(page);
}

export async function openView(page: Page, s: ScenarioDef, view: string) {
  const views = Object.values(s.dashboard.views);
  if (views.length > 1) {
    await page.getByRole("group", { name: "Роль" }).getByRole("button", { name: s.dashboard.views[view].label }).click();
    await expect(page.locator(".app")).toHaveAttribute("data-view", view);
  }
  await waitReady(page);
}

export function breadcrumbs(page: Page): Locator {
  return page.locator(".crumbs").first().locator("button, .crumbs__current");
}

/** Части страницы, которые меняются от прогона к прогону: холст карты и её подписи (раскладка зависит от
 *  отрисовки), время сборки на карточках списка. */
export function volatile(page: Page): Locator[] {
  return [page.locator(".map__canvas"), page.locator(".label"), page.locator(".landing__meta")];
}
