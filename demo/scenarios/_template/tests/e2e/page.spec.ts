// Страница сценария в браузере: карточки всех метрик dashboard.yaml, смена периода перезапрашивает summary.
// Общие проверки (страница открывается, дисклеймер, тема, консоль) делает платформа — core/e2e/specs.
import { expect, isDeployed, openScenario, scenarios, test } from "../../../../core/e2e/lib/fixtures";

const s = scenarios().find((x) => x.id === "__ID__")!;

test("__ID__: карточки метрик и смена периода", async ({ page }) => {
  test.skip(!(await isDeployed(page, s)), "сценарий не развёрнут (neral build __ID__)");
  await openScenario(page, s);
  const metrics = Object.keys((s.dashboard as unknown as { metrics: Record<string, unknown> }).metrics);
  await expect(page.locator("[data-part=kpi-card]")).toHaveCount(metrics.length);
  const answer = page.waitForResponse((r) => r.url().includes("/fn/summary") && r.request().postData()?.includes('"mat"') === true);
  await page.getByRole("group", { name: "Период" }).getByRole("button", { name: "MAT" }).click();
  expect((await answer).status()).toBe(200);
  await expect(page.getByText("NaN")).toHaveCount(0);
  await expect(page).toHaveScreenshot(["__ID__", "tests", "visual", "page.png"], { fullPage: true });
});
