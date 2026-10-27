// Страница Larch Valley в браузере: обзор утреннего отчёта (сигналы, плитки), переход в направление и объект, зимнее
// утро, маркетинг и канал. Общие проверки (страница открывается, дисклеймер, тема, консоль) делает платформа — core/e2e/specs.
import { expect, isDeployed, openScenario, scenarios, test } from "../../../../core/e2e/lib/fixtures";

const s = scenarios().find((x) => x.id === "larch_valley")!;
const shot = (name: string) => ["larch_valley", "tests", "visual", `${name}.png`];

test("larch_valley: летнее утро — сигналы, плитки, бассейн", async ({ page }) => {
  test.skip(!(await isDeployed(page, s)), "сценарий не развёрнут (neral build larch_valley)");
  await openScenario(page, s);
  const signals = page.locator("[data-part=signal]");
  await expect(signals.first()).toBeVisible();
  // сюжеты R2, R5, R4 — первые три сигнала летнего утра
  await expect(signals.nth(0)).toHaveAttribute("data-rule", "capacity");
  await expect(page.locator("[data-part=tile]")).toHaveCount(5);
  await expect(page.getByText("NaN")).toHaveCount(0);
  await expect(page).toHaveScreenshot(shot("summer"), { fullPage: true });
  await signals.nth(0).click();
  await expect(page.getByRole("heading", { name: "Сколько людей одновременно" })).toBeVisible();
  await expect(page.getByText("Вместимость 180")).toBeVisible();
  await expect(page).toHaveScreenshot(shot("pool"), { fullPage: true });
});

test("larch_valley: зимнее утро и гольф", async ({ page }) => {
  test.skip(!(await isDeployed(page, s)), "сценарий не развёрнут (neral build larch_valley)");
  await openScenario(page, s);
  await page.getByRole("group", { name: "Дата показа" }).getByRole("button", { name: "Зимнее утро" }).click();
  await expect(page.getByText("Каток: рейтинг падает")).toBeVisible();
  await expect(page.getByText("Продления членств отстают")).toBeVisible();
  await expect(page).toHaveScreenshot(shot("winter"), { fullPage: true });
  await page.getByRole("group", { name: "Дата показа" }).getByRole("button", { name: "Летнее утро" }).click();
  await page.locator("[data-part=tile][data-direction=golf]").click();
  await expect(page.getByRole("heading", { name: "Выручка по видам услуг" })).toBeVisible();
  await expect(page.getByText("Family and Friends")).toBeVisible();
});

test("larch_valley: маркетинг и Директ", async ({ page }) => {
  test.skip(!(await isDeployed(page, s)), "сценарий не развёрнут (neral build larch_valley)");
  await openScenario(page, s);
  await page.getByRole("navigation", { name: "Дашборды" }).getByRole("button", { name: "Маркетинг и источники" }).click();
  await expect(page.getByRole("heading", { name: "Каналы: от бюджета до выручки" })).toBeVisible();
  await expect(page).toHaveScreenshot(shot("marketing"), { fullPage: true });
  await page.getByRole("button", { name: "Яндекс Директ →" }).click();
  await expect(page.getByText("Гольф — широкие запросы").first()).toBeVisible();
  await expect(page).toHaveScreenshot(shot("direct"), { fullPage: true });
});
