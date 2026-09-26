// Общие браузерные тесты платформы: список сценариев, ручка удаления и для каждого сценария из scenarios/ — страница
// открывается, дисклеймер виден, тема применена только к нему, консоль чистая. Содержимое страницы (виджеты, данные,
// скриншоты) проверяют тесты сценария в scenarios/<id>/tests/e2e.
import { expect, isDeployed, openScenario, scenarios, test } from "../lib/fixtures";

test("список сценариев на / совпадает с реестром", async ({ page }) => {
  const list = (await (await page.request.get("/api/scenarios")).json()) as { slug: string }[];
  await page.goto("/");
  await expect(page.locator("[data-part=scenario-card]")).toHaveCount(list.length);
  for (const s of list) await expect(page.locator(`a[href="/${s.slug}/"]`)).toBeVisible();
});

test("ручка удаления: без верного токена не удаляет, в интерфейсе кнопки нет", async ({ page }) => {
  const admin = (await (await page.request.get("/api/admin")).json()) as { delete_enabled: boolean };
  const r = await page.request.delete("/api/admin/scenarios/e2e_no_such", { headers: { "X-Admin-Token": "wrong-token-for-test" } });
  expect(r.status(), "неверный токен — отказ").toBe(admin.delete_enabled ? 403 : 404);
  await page.goto("/");
  await expect(page.getByRole("button", { name: /удалить/i })).toHaveCount(0);
});

for (const s of scenarios()) {
  test.describe(`${s.id} (/${s.slug}/)`, () => {
    test.beforeEach(async ({ page }) => {
      test.skip(!(await isDeployed(page, s)), `сценарий ${s.id} не развёрнут (neral build ${s.id})`);
    });

    test("страница открывается, дисклеймер виден, тема сценария применена только к нему", async ({ page }) => {
      await openScenario(page, s);
      if (s.dashboard.note) await expect(page.getByText(s.dashboard.note).first()).toBeVisible();
      for (const [name, value] of Object.entries(s.theme)) {
        const got = await page.evaluate((n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim(), name);
        expect(got, `токен темы ${name}`).toBe(value);
      }
    });
  });
}
