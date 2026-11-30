import { authHeaders } from "@/lib/auth";

/** Admin → Monitoring: typy a drobné převody (API /api/admin/monitor). */
export type ProcState = "running" | "ok" | "idle" | "late" | "error" | "paused" | "off" | "unknown";
export type EventKind = "run" | "noop" | "warn" | "error" | "start" | "stop";

export interface Proc {
  service: string; name: string; does: string; page: string; every_min: number | null;
  state: ProcState; why: string; last_ok: string | null; last_error: string | null; last_stored: string | null;
  last_message: string | null; runs_24h: number; changes_24h: number; warnings_24h: number; errors_24h: number;
  activity: string | null; since: string | null; restarts: number | null; mem_mb: number | null; next_run: string | null;
}
export interface DataRow {
  key: string; page: string; name: string; last_at: string | null; count_24h: number;
  detail: { label: string; value: string; at: string | null }[];
}
export interface Category { key: string; title: string; processes: Proc[]; datasets: DataRow[] }
export interface Overview {
  now: string; quiet: boolean; stale: boolean; reported_at: string | null;
  host: { load?: number; mem_used_pct?: number; disk_used_pct?: number; gpu_pct?: number; models?: string[] };
  totals: Partial<Record<ProcState, number>>; categories: Category[];
}
export interface ProcEvent {
  id: number; service: string; name: string; category: string; page: string; kind: EventKind; message: string;
  at: string; last_at: string; count: number; duration_s: number | null;
}
export type EventShow = "changes" | "errors" | "all";

export const STATE: Record<ProcState, { label: string; cls: string; dot: string }> = {
  running: { label: "pracuje", cls: "text-sky-400", dot: "bg-sky-400 animate-pulse" },
  ok: { label: "v pořádku", cls: "text-green-500", dot: "bg-green-500" },
  idle: { label: "čeká", cls: "text-gray-400", dot: "bg-gray-400" },
  late: { label: "zpožděno", cls: "text-amber-500", dot: "bg-amber-500" },
  error: { label: "chyba", cls: "text-red-400", dot: "bg-red-500" },
  paused: { label: "víkend", cls: "text-gray-400", dot: "bg-indigo-400" },
  off: { label: "vypnuto", cls: "text-gray-500", dot: "bg-gray-600" },
  unknown: { label: "neznámý", cls: "text-gray-500", dot: "bg-gray-600" },
};

export const KIND: Record<EventKind, { label: string; cls: string }> = {
  run: { label: "hotovo", cls: "text-green-500" },
  noop: { label: "beze změny", cls: "text-gray-500" },
  warn: { label: "varování", cls: "text-amber-500" },
  error: { label: "chyba", cls: "text-red-400" },
  start: { label: "start", cls: "text-sky-400" },
  stop: { label: "stop", cls: "text-gray-400" },
};

/** „před 5 min“; víc než 2 dny = datum. */
export function ago(iso: string | null, now: number): string {
  if (!iso) return "nikdy";
  const s = Math.round((now - Date.parse(iso)) / 1000);
  if (s < 0) return `za ${span(-s)}`;
  return s < 45 ? "právě teď" : `před ${span(s)}`;
}
function span(s: number): string {
  if (s < 90 * 60) return `${Math.max(1, Math.round(s / 60))} min`;
  if (s < 48 * 3600) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} d`;
}

/** Jak často má běžet. */
export function every(min: number | null): string {
  if (min === null) return "na vyžádání";
  if (min < 60) return `každé ${min} min`;
  if (min < 1440) return min === 60 ? "každou hodinu" : `každých ${min / 60} h`;
  return "denně";
}

const ORDER: ProcState[] = ["error", "late", "running", "unknown", "ok", "idle", "paused", "off"];
/** Problémy nahoru, vypnuté dolů. */
export const byState = (a: Proc, b: Proc) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state);

async function get<T>(path: string): Promise<T> {
  const r = await fetch(`/api/admin/monitor/${path}`, { headers: authHeaders(), cache: "no-store" });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `Chyba ${r.status}`);
  return j as T;
}
export const fetchOverview = () => get<Overview>("overview");
export const fetchEvents = (o: { show: EventShow; category?: string; service?: string }) => {
  const q = new URLSearchParams({ hours: "24", show: o.show });
  if (o.service) q.set("service", o.service); else if (o.category) q.set("category", o.category);
  return get<{ events: ProcEvent[] }>(`events?${q}`).then((r) => r.events);
};
