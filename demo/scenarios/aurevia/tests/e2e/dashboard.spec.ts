// Дашборд Ауревии по views из dashboard.yaml: виджеты, KPI, скриншот-эталон, drill-down, фильтр, кластеры точек.
import { expect, isDeployed, scenarios, test } from "../../../../core/e2e/lib/fixtures";
import { breadcrumbs, openScenario, openView, volatile, waitReady } from "./page";

const s = scenarios().find((x) => x.id === "aurevia")!;

test.describe("Ауревия: дашборд", () => {
  test.beforeEach(async ({ page }) => {
    test.skip(!(await isDeployed(page, s)), "Ауревия не развёрнута (neral build aurevia)");
  });

  for (const [v, view] of Object.entries(s.dashboard.views)) {
    if (view.widgets.some((w) => w.type === "map" && w.cluster_values)) {
      test(`view ${v}: кластер из всех точек листа = лист (функция groups)`, async ({ page }) => {
        type Node = { id: string; has_children: boolean; metrics: Record<string, { value: number | null; status: string }> };
        const fn = async <T>(name: string, data: object) => {
          const r = await page.request.post(`/api/${s.slug}/fn/${name}`, { data });
          expect(r.status(), `${name}: ${await r.text().catch(() => "")}`.slice(0, 200)).toBe(200);
          return (await r.json()) as T;
        };
        const pg = await fn<{ period: { max_month: string }; roots: Record<string, string> }>("page", {});
        const ctx = { view: v, period: "month", month: pg.period.max_month, filters: {} };
        // спуск по первым детям до листа с точками
        let node = pg.roots[view.hierarchy];
        let kids = await fn<{ child_type: string; children: Node[] }>("node_children", { ...ctx, node });
        while (kids.child_type !== "outlet") {
          const next = kids.children.find((c) => c.has_children);
          expect(next, "есть узел, в который можно провалиться").toBeTruthy();
          node = next!.id;
          kids = await fn("node_children", { ...ctx, node });
        }
        const me = await fn<{ node: Node }>("node_self", { ...ctx, node });
        const pts = kids.children.map((c) => c.id);
        const half = Math.ceil(pts.length / 2);
        const groups = Object.fromEntries([...pts.map((id, i) => [id, i < half ? "g:a" : "g:b"]), ["g:a", "g:all"], ["g:b", "g:all"]]);
        const got = await fn<Record<string, { metrics: Node["metrics"] }>>("groups", { ...ctx, node, groups });
        expect(Object.keys(got).sort()).toEqual(["g:a", "g:all", "g:b"]);
        for (const m of view.metrics) {
          const want = me.node.metrics[m];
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
      for (const w of view.widgets) await expect(page.locator(`[data-widget="${w.type}"]`).first()).toBeVisible();
      await expect(page.locator("[data-part=kpi-card]")).toHaveCount(view.metrics.length);
      await expect(page.getByText("NaN")).toHaveCount(0);
      await expect(page).toHaveScreenshot([s.id, "tests", "visual", `${v}.png`], { fullPage: true, mask: volatile(page) });
    });

    test(`view ${v}: drill-down и фильтр`, async ({ page }) => {
      await openScenario(page, s);
      await openView(page, s, v);
      const depth = await breadcrumbs(page).count();
      const target = page.locator(".label:not(.is-hidden)").first();
      await target.click();
      await waitReady(page);
      await expect(breadcrumbs(page)).toHaveCount(depth + 1);
      await breadcrumbs(page).first().click(); // назад к корню
      await waitReady(page);
      const select = page.locator("[data-part=filter] select:enabled").first();
      const values = await select.locator("option").evaluateAll((os) => os.map((o) => (o as HTMLOptionElement).value));
      await select.selectOption(values[1]);
      await waitReady(page);
      await expect(select).toHaveClass(/is-set/);
      await expect(page.locator(".error")).toHaveCount(0);
    });
  }
});
