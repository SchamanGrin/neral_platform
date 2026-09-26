// Общие браузерные тесты платформы: для каждого сценария из scenarios/ и каждого его view — страница,
// виджеты из dashboard.yaml, KPI, тема, drill-down, фильтр и скриншот-эталон. Специфика сценария — в его
// tests/e2e, здесь только то, что одинаково для всех.
import {
  breadcrumbs, expect, isDeployed, openScenario, openView, scenarios, test, volatile, waitReady,
} from "../lib/fixtures";

test("список сценариев на / совпадает с реестром", async ({ page }) => {
  const list = (await (await page.request.get("/api/scenarios")).json()) as { slug: string }[];
  await page.goto("/");
  await expect(page.locator("[data-part=scenario-card]")).toHaveCount(list.length);
  for (const s of list) await expect(page.locator(`a[href="/${s.slug}/"]`)).toBeVisible();
});

test("ручка удаления: без верного токена не удаляет, в интерфейсе кнопки нет", async ({ page }) => {
  const admin = (await (await page.request.get("/api/admin")).json()) as { delete_enabled: boolean };
  const r = await page.request.delete("/api/admin/scenarios/aurevia", { headers: { "X-Admin-Token": "wrong-token-for-test" } });
  expect(r.status(), "неверный токен — отказ").toBe(admin.delete_enabled ? 403 : 404);
  await page.goto("/");
  await expect(page.getByRole("button", { name: /удалить/i })).toHaveCount(0);
});

for (const s of scenarios()) {
  test.describe(`${s.id} (/${s.slug}/)`, () => {
    test.beforeEach(async ({ page }) => {
      test.skip(!(await isDeployed(page, s)), `сценарий ${s.id} не развёрнут (neral build ${s.id})`);
    });

    test("страница открывается, тема сценария применена только к нему", async ({ page }) => {
      await openScenario(page, s);
      await expect(page.locator("html")).toHaveAttribute("data-scenario", s.id);
      if (s.dashboard.note) await expect(page.locator(".brand__note")).toHaveText(s.dashboard.note);
      for (const [name, value] of Object.entries(s.theme)) {
        const got = await page.evaluate((n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim(), name);
        expect(got, `токен темы ${name}`).toBe(value);
      }
    });

    for (const [v, view] of Object.entries(s.dashboard.views)) {
      if (view.widgets.some((w) => w.type === "map" && w.cluster_values)) {
        test(`view ${v}: кластер из всех точек листа = лист (group_values)`, async ({ page }) => {
          type Node = { id: string; has_children: boolean; metrics: Record<string, { value: number | null; status: string }> };
          type Scr = { node: Node; child_type: string; children: (Node & { lat: number | null })[] };
          const meta = (await (await page.request.get(`/api/${s.slug}/meta`)).json()) as
            { period: { max_month: string }; views: Record<string, { root: string }> };
          const screen = async (node: string) => (await (await page.request.get(
            `/api/${s.slug}/screen?view=${v}&node=${encodeURIComponent(node)}&period=month&month=${meta.period.max_month}`)).json()) as Scr;
          // спуск по первым детям до листа с точками
          let scr = await screen(meta.views[v].root);
          while (scr.child_type !== "outlet") {
            const next = scr.children.find((c) => c.has_children);
            expect(next, "есть узел, в который можно провалиться").toBeTruthy();
            scr = await screen(next!.id);
          }
          const pts = scr.children.map((c) => c.id);
          const half = Math.ceil(pts.length / 2);
          const groups = Object.fromEntries([...pts.map((id, i) => [id, i < half ? "g:a" : "g:b"]), ["g:a", "g:all"], ["g:b", "g:all"]]);
          const r = await page.request.post(`/api/${s.slug}/groups`, {
            data: { view: v, node: scr.node.id, period: "month", month: meta.period.max_month, filters: {}, groups },
          });
          expect(r.status()).toBe(200);
          const got = (await r.json()) as Record<string, { metrics: Node["metrics"] }>;
          expect(Object.keys(got).sort()).toEqual(["g:a", "g:all", "g:b"]);
          for (const m of view.metrics) {
            const want = scr.node.metrics[m];
            const all = got["g:all"].metrics[m];
            expect(all.status, `${m}: статус группы = статус листа`).toBe(want.status);
            if (want.value === null) expect(all.value).toBeNull();
            else expect(Math.abs(all.value! - want.value) / Math.max(1, Math.abs(want.value)), `${m}: значение`).toBeLessThan(1e-6);
          }
        });
      }

      test(`view ${v}: виджеты, KPI и скриншот`, async ({ page }) => {
        await openScenario(page, s);
        await openView(page, s, v);
        for (const w of view.widgets) {
          if (!w.type.includes(":")) await expect(page.locator(`[data-widget="${w.type}"]`).first()).toBeVisible();
        }
        if (view.widgets.some((w) => w.type === "kpi_cards")) {
          const cards = page.locator("[data-part=kpi-card]");
          await expect(cards).toHaveCount(view.metrics.length);
          await expect(page.getByText("NaN")).toHaveCount(0);
        }
        await expect(page).toHaveScreenshot([s.id, "tests", "visual", `${v}.png`], { fullPage: true, mask: volatile(page) });
      });

      test(`view ${v}: drill-down и фильтр`, async ({ page }) => {
        await openScenario(page, s);
        await openView(page, s, v);
        const depth = await breadcrumbs(page).count();
        const target = view.widgets.some((w) => w.type === "table")
          ? page.locator("[data-widget=table] tr.is-drill").first()
          : page.locator(".label:not(.is-hidden)").first();
        if (await target.count()) {
          await target.click();
          await waitReady(page);
          await expect(breadcrumbs(page)).toHaveCount(depth + 1);
          await breadcrumbs(page).first().click(); // назад к корню
          await waitReady(page);
        }
        const select = page.locator("[data-part=filter] select:enabled").first();
        if (await select.count()) {
          const values = await select.locator("option").evaluateAll((os) => os.map((o) => (o as HTMLOptionElement).value));
          if (values.length > 1) {
            await select.selectOption(values[1]);
            await waitReady(page);
            await expect(select).toHaveClass(/is-set/);
            await expect(page.locator(".error")).toHaveCount(0);
          }
        }
      });
    }
  });
}
