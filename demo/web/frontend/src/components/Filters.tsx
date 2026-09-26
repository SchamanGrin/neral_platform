import { useMemo } from "react";
import type { FilterOptions, Filters as F, Meta, Period, PeriodType, ViewId } from "../api";
import { addMonths, comparisonLabel, parseMonth, periodLabel } from "../format";

const PERIODS: [PeriodType, string][] = [["month", "Month"], ["quarter", "Quarter"], ["ytd", "YTD"], ["mat", "MAT"]];

/** Месяцы, для которых есть база прошлого года: окно «год назад» не раньше первого месяца данных. */
export function periodOptions(type: PeriodType, meta: Meta): string[] {
  const { min_month, max_month } = meta.period;
  const first = addMonths(min_month, type === "mat" ? 23 : 12);
  const out: string[] = [];
  for (let m = max_month; m >= first; m = addMonths(m, -1)) {
    const { mo } = parseMonth(m);
    // квартал — последний месяц квартала (текущий неполный — последний фактический)
    if (type === "quarter" && m !== max_month && mo % 3 !== 2) continue;
    out.push(m);
  }
  return out;
}

export function fitPeriod(type: PeriodType, month: string, meta: Meta): string {
  const opts = periodOptions(type, meta);
  if (opts.includes(month)) return month;
  if (type === "quarter") {
    const { y, mo } = parseMonth(month);
    const hit = opts.find((m) => { const p = parseMonth(m); return p.y === y && Math.floor(p.mo / 3) === Math.floor(mo / 3); });
    if (hit) return hit;
  }
  return opts[0];
}

interface Props {
  view: ViewId;
  options: FilterOptions;
  filters: F;
  onFilters: (f: F) => void;
}

/** Глобальный контрол периода (п. 3 ТЗ): тип периода, месяц и строка сравнения. Живёт в шапке. */
export function PeriodControl({ meta, period, onPeriod }: { meta: Meta; period: Period; onPeriod: (p: Period) => void }) {
  const months = useMemo(() => periodOptions(period.type, meta), [period.type, meta]);
  return (
    <div className="period-control">
      <div className="segmented segmented--sm" role="group" aria-label="Тип периода">
        {PERIODS.map(([t, l]) => (
          <button key={t} aria-pressed={period.type === t}
                  onClick={() => onPeriod({ type: t, month: fitPeriod(t, period.month, meta) })}>{l}</button>
        ))}
      </div>
      <div className="field field--bare">
        <select value={period.month} onChange={(e) => onPeriod({ ...period, month: e.target.value })} aria-label="Период">
          {months.map((m) => <option key={m} value={m}>{periodLabel(period.type, m)}</option>)}
        </select>
      </div>
      <span className="compare">{comparisonLabel(period.type, period.month)}</span>
    </div>
  );
}

function Select(props: {
  label: string; value: string | number | null; all: string; disabled?: boolean;
  items: { value: string | number; label: string }[]; onChange: (v: string | null) => void;
}) {
  const { label, value, all, items, disabled, onChange } = props;
  return (
    <label className="field">
      <span className="field__label">{label}</span>
      <select
        className={value !== null ? "is-set" : ""}
        value={value ?? ""}
        disabled={disabled || items.length === 0}
        onChange={(e) => onChange(e.target.value === "" ? null : e.target.value)}
      >
        <option value="">{all}</option>
        {items.map((i) => <option key={i.value} value={i.value}>{i.label}</option>)}
      </select>
    </label>
  );
}

const uniq = <T,>(xs: T[]) => [...new Set(xs)];

/** Глобальные фильтры (п. 18, 26 ТЗ). Зависимые: категория → подкатегория → SKU, канал → сеть. */
export function Filters({ view, options, filters, onFilters }: Props) {
  const products = options.products;
  const brands = uniq(products.map((p) => p.brand));
  const inBrand = products.filter((p) => !filters.brand || p.brand === filters.brand);
  const categories = uniq(inBrand.map((p) => p.category));
  const inCat = inBrand.filter((p) => !filters.category || p.category === filters.category);
  const subcats = uniq(inCat.map((p) => p.subcategory_key)).map((k) => {
    const p = inCat.find((x) => x.subcategory_key === k)!;
    return { value: k, label: filters.category ? p.subcategory : `${p.subcategory} (${p.category})` };
  });
  const skus = inCat.filter((p) => !filters.subcategory_key || p.subcategory_key === filters.subcategory_key);
  const channels = uniq(options.retailers.map((r) => r.channel_id)).map((id) => ({
    value: id, label: options.retailers.find((r) => r.channel_id === id)!.channel_name,
  }));
  const retailers = options.retailers.filter((r) => !filters.channel || r.channel_id === filters.channel);

  const set = (patch: Partial<F>) => {
    const f = { ...filters, ...patch };
    // сброс несовместимых значений нижних уровней
    const prods = products.filter((p) => (!f.brand || p.brand === f.brand) && (!f.category || p.category === f.category));
    if (f.subcategory_key && !prods.some((p) => p.subcategory_key === f.subcategory_key)) f.subcategory_key = null;
    if (f.sku && !prods.some((p) => p.sku_id === f.sku && (!f.subcategory_key || p.subcategory_key === f.subcategory_key))) f.sku = null;
    if (f.retailer && f.channel && !options.retailers.some((r) => r.retailer_id === f.retailer && r.channel_id === f.channel)) f.retailer = null;
    onFilters(f);
  };

  return (
    <section className="filters">
      <Select label="Категория" value={filters.category} all="Все категории"
              items={categories.map((c) => ({ value: c, label: c }))} onChange={(v) => set({ category: v })} />
      {view === "ce" && (
        <>
          <Select label="Подкатегория" value={filters.subcategory_key} all="Все подкатегории" items={subcats}
                  onChange={(v) => set({ subcategory_key: v })} />
          <Select label="SKU" value={filters.sku} all="Все SKU"
                  items={skus.map((p) => ({ value: p.sku_id, label: p.sku_name }))} onChange={(v) => set({ sku: v })} />
        </>
      )}
      <Select label="Бренд" value={filters.brand} all={brands.length === 1 ? brands[0] : "Все бренды"}
              items={brands.length > 1 ? brands.map((b) => ({ value: b, label: b })) : []}
              onChange={(v) => set({ brand: v })} />
      <Select label="Канал" value={filters.channel} all="Все каналы" items={channels}
              onChange={(v) => set({ channel: v === null ? null : Number(v) })} />
      <Select label="Сеть" value={filters.retailer} all="Все сети"
              items={retailers.map((r) => ({ value: r.retailer_id, label: r.retailer_name }))}
              onChange={(v) => set({ retailer: v === null ? null : Number(v) })} />
    </section>
  );
}
