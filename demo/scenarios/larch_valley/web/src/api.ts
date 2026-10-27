// Типы ответов функций страницы (sql/api.sql, sql/api_marketing.sql) и хук вызова через клиент @platform.
import { useEffect, useState } from "react";
import type { ScenarioClient } from "@platform";

export interface Config {
  title: string;
  note: string;
  views: Record<string, { name: string }>;
  presets: { key: string; name: string; date: string }[];
  default_preset: string;
  marketing: { default_to: string; periods: Record<string, { name: string; days?: number }>; default_period: string };
  segments: Record<string, string>;
  formats: Record<string, string>;
  directions: Record<string, { name: string; color: string }>;
}

export interface Meta {
  period: { min: string; max: string };
  seasons: Record<string, { from: string; to: string }>;
  objects: { object: string; name: string; direction: string; capacity: number | null }[];
  channels: { channel: string; name: string }[];
  campaigns: { campaign: string; channel: string; name: string; interest: string }[];
}

export interface Peak { people: number; hour: number; capacity: number; pct: number }

export interface Tile {
  direction: string;
  name: string;
  revenue: number;
  yoy: number | null;
  season_share: number | null;
  open_objects: string[];
  alert: boolean | null;
  spark: number[];
  metric: Record<string, unknown> | null;
}

export interface Overview {
  date: string;
  yesterday: string;
  season_start: string;
  season: string;
  filtered: boolean;
  kpi: {
    revenue: number | null; revenue_yoy: number | null; revenue_plan: number | null; revenue_vs_plan: number | null;
    week: number | null; week_yoy: number | null; season: number | null; season_plan: number | null;
    season_plan_pct: number | null; season_yoy: number | null; guests: number; guests_yoy: number | null;
  };
  tiles: Tile[];
  days: string[];
  daily: Record<string, number[]>;
  wallet: {
    guests: number | null; per_guest: number | null; per_guest_ly: number | null; yoy: number | null;
    by_direction: { direction: string; per_guest: number }[] | null; fnb_linked_pct: number | null;
  };
}

export interface Signal {
  rank: number; rule: string; direction: string | null; object: string | null; title: string; body: string;
  impact: number; streak: number;
}

export interface DirectionData {
  date: string;
  yesterday: string;
  season_start: string;
  direction: string;
  name: string;
  kpi: {
    revenue: number | null; revenue_yoy: number | null; season: number | null; season_plan: number | null;
    season_plan_pct: number | null; guests: number; metric: Record<string, unknown> | null;
  };
  items: { kind: string; yesterday: number; week: number; season: number; season_yoy: number | null }[] | null;
  load: { object: string; capacity: number; unit: string; days: string[]; hours: number[]; values: number[][] } | null;
  objects: { object: string; name: string; open: boolean; revenue: number | null; yoy: number | null; visits: number;
    rating: number | null; detail: boolean }[] | null;
  events: { event_id: number; name: string; kind: string; level: string | null; date: string; players: number;
    upcoming: boolean; value: number; fnb_effect: number | null; houses: number }[] | null;
  extra: Record<string, any> | null;
}

export interface ObjectData {
  date: string;
  yesterday: string;
  object: string;
  name: string;
  direction: string;
  capacity: number | null;
  kpi: { revenue: number | null; revenue_yoy: number | null; visits: number; visits_yoy: number | null;
    peak: Peak | null; rating: number | null; rating_3d_ago: number | null; negative_3d: number | null };
  hourly: { date: string; values: number[] }[];
  hours: number[];
  sales: { name: string; qty: number; revenue: number; yoy: number | null }[] | null;
  reviews: { date: string; hour: number; platform: string; rating: number; body: string }[] | null;
  forecast: { days: { date: string; temp: number }[]; temp_max: number; expected_peak_pct: number | null } | null;
}

export interface ChannelRow {
  channel: string; name: string; budget: number | null; contacts: number; leads: number; paid: number;
  revenue: number; cost_per_contact: number | null; revenue_per_rub: number | null; budget_share: number | null;
  revenue_share: number | null; contacts_share: number | null;
}

export interface MarketingData {
  from: string; to: string; b2x: string; interest: string | null;
  kpi: { contacts: number; contacts_yoy: number | null; known_pct: number | null; known_target: number;
    budget: number | null; cost_per_contact: number | null; revenue: number; revenue_per_rub: number | null;
    missed_pct: number | null; missed_weekend_pct: number | null; missed: number; missed_no_callback: number;
    calls: number };
  channels: ChannelRow[];
  missed_by_dow: { dow: number; pct: number | null }[];
  b2b: { contacts: number; leads: number; deals: number; revenue: number | null; avg_deal: number | null;
    avg_b2c: number | null; sources: { channel: string; deals: number }[] | null };
  total: { budget: number | null; contacts: number; leads: number; paid: number; revenue: number;
    cost_per_contact: number | null; revenue_per_rub: number | null };
}

export interface Campaign {
  campaign: string; name: string; interest: string; budget: number | null; clicks: number | null; contacts: number;
  leads: number; paid: number; revenue: number; revenue_per_rub: number | null; budget_share: number | null;
  buys: { direction: string; amount: number }[] | null;
}

export interface ChannelData {
  from: string; to: string; channel: string; name: string;
  kpi: { budget: number | null; budget_share: number | null; contacts: number; contacts_share: number | null;
    cost_per_contact: number | null; paid: number; paid_pct: number | null; revenue: number;
    revenue_per_rub: number | null; resort_revenue_per_rub: number | null };
  campaigns: Campaign[];
  buys: { direction: string; amount: number }[] | null;
}

/** Вызов функции страницы с отменой при смене параметров. */
export function useFn<T>(client: ScenarioClient, name: string, params: Record<string, unknown> | null) {
  const [state, setState] = useState<{ data: T | null; error: string | null; key: string }>({ data: null, error: null, key: "" });
  const key = params ? `${name}:${JSON.stringify(params)}` : "";
  useEffect(() => {
    if (!params) return;
    const ctl = new AbortController();
    client.fn<T>(name, params, ctl.signal)
      .then((data) => setState({ data, error: null, key }))
      .catch((e) => { if (!ctl.signal.aborted) setState({ data: null, error: String(e), key }); });
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, key]);
  return { data: state.key === key ? state.data : null, error: state.key === key ? state.error : null };
}
