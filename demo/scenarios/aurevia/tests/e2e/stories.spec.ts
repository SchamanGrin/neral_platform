// Сюжеты Ауревии в браузере: то, что увидит зритель на карте CD (дополняет expect_kpi в scenario.yaml).
import { expect, scenarios, test } from "../../../../core/e2e/lib/fixtures";
import { openScenario, openView } from "./page";

const s = scenarios().find((x) => x.id === "aurevia")!;

test("Ауревия, CD: Юг и Сибирь падают по Sell-out, Волга растёт (август 2026)", async ({ page }) => {
  await openScenario(page, s);
  await openView(page, s, "cd");
  const label = (name: string) => page.locator(".label", { has: page.locator(".label__name", { hasText: name }) });
  // первая строка подписи — Sell-out
  await expect(label("Юг").locator(".label__row").first().locator(".st-negative")).toHaveCount(1);
  await expect(label("Сибирь").locator(".label__row").first().locator(".st-negative")).toHaveCount(1);
  await expect(label("Волга").locator(".label__row").first().locator(".st-positive")).toHaveCount(1);
});
