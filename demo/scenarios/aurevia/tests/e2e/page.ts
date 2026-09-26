// Помощники тестов страницы Ауревии: готовность страницы, переключение view, breadcrumb, изменчивые части скриншота.
import { expect, openScenario as openPlatform, type ScenarioDef } from "../../../../core/e2e/lib/fixtures";
import type { Locator, Page } from "@playwright/test";

/** Страница перестала грузить данные: нет скелетонов, спиннеров, затемнения карты, сеть затихла. */
export async function waitReady(page: Page) {
  await expect(page.locator(".skeleton")).toHaveCount(0);
  await expect(page.locator(".spinner")).toHaveCount(0);
  await expect(page.locator(".map__overlay")).toHaveCount(0);
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(800); // подгонка карты к узлу — анимация 600 мс
}

export async function openScenario(page: Page, s: ScenarioDef) {
  await openPlatform(page, s);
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
 *  отрисовки). */
export function volatile(page: Page): Locator[] {
  return [page.locator(".map__canvas"), page.locator(".label")];
}
