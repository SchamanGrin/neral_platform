// Общие элементы страницы: карточка KPI, отклонение, мини-график, полоса, состояние загрузки.
import type { ReactNode } from "react";
import { deltaCls, pct } from "./format";

export function Delta({ v, suffix = "", digits = 0 }: { v: number | null | undefined; suffix?: string; digits?: number }) {
  if (v == null) return null;
  return <span className={`lv-delta ${deltaCls(v)}`}>{pct(v, digits)}{suffix}</span>;
}

export function Kpi({ label, value, children, tone }: { label: string; value: ReactNode; children?: ReactNode; tone?: string }) {
  return (
    <div className="lv-card" data-part="kpi-card">
      <div className="lv-lbl">{label}</div>
      <div className={`lv-big ${tone ?? ""}`}>{value}</div>
      {children && <div className="lv-kpi-sub">{children}</div>}
    </div>
  );
}

export function Spark({ values }: { values: number[] }) {
  const mx = Math.max(...values, 1);
  return (
    <span className="lv-spark" aria-hidden="true">
      {values.map((v, i) => <span key={i} style={{ height: `${Math.max(2, Math.round((v / mx) * 38))}px` }} />)}
    </span>
  );
}

export function Bar({ share, color }: { share: number; color: string }) {
  return (
    <span className="lv-bar">
      <span style={{ width: `${Math.max(0.6, Math.min(100, share))}%`, background: color }} />
    </span>
  );
}

export function Loading() {
  return <div className="lv-loading" role="status">Загрузка…</div>;
}

export function Failure({ error }: { error: string }) {
  return <div className="lv-error" role="alert">Ошибка загрузки: {error}</div>;
}

export function Section({ title, aside, children, className }: { title: string; aside?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`lv-card ${className ?? ""}`}>
      <div className="lv-sec-head">
        <h2>{title}</h2>
        {aside && <span className="lv-muted">{aside}</span>}
      </div>
      {children}
    </section>
  );
}

export function AlertIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
      <path d="M8 2 L14.5 13.5 H1.5 Z" /><path d="M8 6.5 V9.5" /><path d="M8 11.6 V11.7" />
    </svg>
  );
}
