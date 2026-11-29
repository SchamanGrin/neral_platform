// Форматирование чисел страницы: рубли (млн / тыс.), проценты со знаком, даты по-русски.

const MINUS = "−";

export function rub(x: number | null | undefined, unit = true): string {
  if (x == null) return "—";
  const u = unit ? " ₽" : "";
  if (Math.abs(x) >= 1e6) return `${(x / 1e6).toFixed(2).replace(".", ",")} млн${u}`;
  if (Math.abs(x) >= 1e3) return `${Math.round(x / 1e3).toLocaleString("ru-RU")} тыс.${u}`;
  return `${Math.round(x).toLocaleString("ru-RU")}${u}`;
}

export function money(x: number | null | undefined): string {
  return x == null ? "—" : `${Math.round(x).toLocaleString("ru-RU")} ₽`;
}

export function num(x: number | null | undefined, digits = 0): string {
  if (x == null) return "—";
  return x.toLocaleString("ru-RU", { maximumFractionDigits: digits, minimumFractionDigits: digits }).replace("-", MINUS);
}

export function pct(x: number | null | undefined, digits = 0, sign = true): string {
  if (x == null) return "—";
  const v = num(Math.abs(x), digits);
  if (!sign) return `${v}%`;
  return `${x > 0 ? "+" : x < 0 ? MINUS : ""}${v}%`;
}

export function deltaCls(x: number | null | undefined): string {
  return x == null ? "flat" : x >= 0 ? "pos" : "neg";
}

const MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
  "ноября", "декабря"];
const DOW = ["воскресенье", "понедельник", "вторник", "среда", "четверг", "пятница", "суббота"];
const DOW_SHORT = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];

export const parseDate = (s: string) => new Date(`${s}T12:00:00`);
export const iso = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
export const addDays = (s: string, n: number) => {
  const d = parseDate(s);
  d.setDate(d.getDate() + n);
  return iso(d);
};

export function longDate(s: string): string {
  const d = parseDate(s);
  const w = DOW[d.getDay()];
  return `${w[0].toUpperCase()}${w.slice(1)}, ${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
}

export function shortDate(s: string): string {
  const d = parseDate(s);
  return `${DOW_SHORT[d.getDay()]}, ${d.getDate()} ${MONTHS[d.getMonth()]}`;
}

export function dayMonth(s: string): string {
  const d = parseDate(s);
  return `${d.getDate()} ${MONTHS[d.getMonth()]}`;
}

export function dayLabel(s: string): { label: string; weekend: boolean } {
  const d = parseDate(s);
  return { label: String(d.getDate()), weekend: d.getDay() === 0 || d.getDay() === 6 };
}

export function dowShort(s: string): string {
  return DOW_SHORT[parseDate(s).getDay()];
}

/** Слово после числа: 1 отзыв, 2 отзыва, 5 отзывов. */
export function plural(n: number, one: string, few: string, many: string): string {
  const a = Math.abs(n) % 100;
  const b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b === 1) return one;
  if (b >= 2 && b <= 4) return few;
  return many;
}
