// Форматирование чисел по п. 30 ТЗ: «1,16 млрд ₽», «8,4 млн шт.», «14,2%», «+7,1%», «−0,6 п.п.».
// Минус — типографский (U+2212), разделитель дробной части — запятая, знак «+» всегда для роста.
import type { MetricDef, MetricValue, PeriodType, Trend } from "./api";

const MINUS = "−";
const NBSP = " ";
export const NO_DATA = "—";

function num(v: number, digits: number): string {
  return v.toLocaleString("ru-RU", { minimumFractionDigits: digits, maximumFractionDigits: digits }).replace("-", MINUS);
}

// 3 значащие цифры для крупных величин: 1,16 млрд; 842 млн; 12,4 тыс.
function scaled(v: number, unit: string): string {
  const a = Math.abs(v);
  const steps: [number, string][] = [[1e9, "млрд"], [1e6, "млн"], [1e3, "тыс."]];
  for (const [base, name] of steps) {
    if (a >= base) {
      const x = v / base;
      const d = Math.abs(x) >= 100 ? 0 : Math.abs(x) >= 10 ? 1 : 2;
      return `${num(x, name === "млрд" ? d : Math.min(d, 1))}${NBSP}${name}${NBSP}${unit}`;
    }
  }
  return `${num(v, 0)}${NBSP}${unit}`;
}

/** Единицы платформы: rub, units, pct. Своя единица сценария — число с digits знаками и unit_label. */
export function formatValue(def: MetricDef, v: number | null | undefined): string {
  if (v === null || v === undefined) return NO_DATA;
  switch (def.value_unit) {
    case "rub":
      return scaled(v, "₽");
    case "units":
      return scaled(v, "шт.");
    case "pct":
      return `${num(v, 1)}%`;
    default:
      return `${num(v, def.digits ?? 1)}${def.unit_label ? NBSP + def.unit_label : ""}`;
  }
}

export function formatDelta(def: MetricDef, v: number | null | undefined): string {
  if (v === null || v === undefined) return NO_DATA;
  const r = Math.round(v * 10) / 10;
  const s = num(r === 0 ? 0 : r, 1); // округлилось до нуля — без знака, не «−0,0»
  const signed = r > 0 ? `+${s}` : s;
  return def.yoy_unit === "pp" ? `${signed}${NBSP}п.п.` : `${signed}%`;
}

export const ARROW: Record<Trend, string> = { up: "↑", down: "↓", flat: "→", no_data: "" };

export function trendLabel(t: Trend): string {
  return { up: "улучшение", down: "ухудшение", flat: "без существенных изменений", no_data: "нет данных" }[t];
}

export function yoyLine(def: MetricDef, m: MetricValue | undefined): string {
  if (!m || m.yoy === null) return NO_DATA;
  return formatDelta(def, m.yoy);
}

// ---------------------------------------------------------------- периоды

const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"];
const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

export const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

export function parseMonth(m: string): { y: number; mo: number } {
  return { y: Number(m.slice(0, 4)), mo: Number(m.slice(5, 7)) - 1 };
}

export function monthKey(y: number, mo: number): string {
  const d = new Date(Date.UTC(y, mo, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-01`;
}

export function addMonths(m: string, k: number): string {
  const { y, mo } = parseMonth(m);
  return monthKey(y, mo + k);
}

/** Подпись периода: «Август 2026», «Q3 2026 (июл–авг)», «YTD янв–авг 2026», «MAT сен 2025 – авг 2026». */
export function periodLabel(type: PeriodType, month: string, shift = 0): string {
  const { y, mo } = parseMonth(addMonths(month, shift));
  switch (type) {
    case "month":
      return `${cap(MONTHS[mo])} ${y}`;
    case "quarter": {
      const q0 = Math.floor(mo / 3) * 3;
      const part = mo - q0 < 2 ? ` (${MONTHS_SHORT[q0]}–${MONTHS_SHORT[mo]})` : "";
      return `Q${q0 / 3 + 1} ${y}${part}`;
    }
    case "ytd":
      return mo === 0 ? `YTD янв ${y}` : `YTD янв–${MONTHS_SHORT[mo]} ${y}`;
    case "mat": {
      const s = parseMonth(addMonths(month, shift - 11));
      return `MAT ${MONTHS_SHORT[s.mo]} ${s.y} – ${MONTHS_SHORT[mo]} ${y}`;
    }
  }
}

/** Строка сравнения (п. 3 ТЗ): «Август 2026 vs Август 2025». */
export function comparisonLabel(type: PeriodType, month: string): string {
  return `${periodLabel(type, month)} vs ${periodLabel(type, month, -12)}`;
}
