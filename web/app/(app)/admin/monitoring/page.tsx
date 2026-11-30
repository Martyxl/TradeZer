"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Activity, ArrowLeft, RefreshCw } from "lucide-react";
import { MonitorView, type MonitorFilter } from "@/components/admin/MonitorView";
import { useAuth } from "@/lib/auth";
import { fetchEvents, fetchOverview, type Overview, type ProcEvent } from "@/lib/monitor";

const REFRESH_MS = 30_000;

export default function MonitoringPage() {
  const { user, loading } = useAuth();
  const router = useRouter();
  const [data, setData] = useState<Overview | null>(null);
  const [events, setEvents] = useState<ProcEvent[] | null>(null);
  const [filter, setFilter] = useState<MonitorFilter>({ category: null, service: null, show: "changes" });
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const admin = !!user?.is_admin;

  useEffect(() => { if (!loading && !admin) router.replace("/dashboard"); }, [loading, admin, router]);

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const [o, e] = await Promise.all([fetchOverview(), fetchEvents({ show: filter.show, category: filter.category ?? undefined, service: filter.service ?? undefined })]);
      setData(o); setEvents(e); setErr(null); setNow(Date.now());
    } catch (e) { setErr(e instanceof Error ? e.message : "Načtení selhalo"); } finally { setBusy(false); }
  }, [filter]);

  // obnovuje se jen na viditelné záložce (jinak by zbytečně budila databázi)
  useEffect(() => {
    if (!admin) return;
    void load();
    const id = setInterval(() => { if (document.visibilityState === "visible") void load(); }, REFRESH_MS);
    return () => clearInterval(id);
  }, [admin, load]);

  if (loading || !admin) return <div className="h-40 animate-pulse rounded-xl bg-panel" />;
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2">
        <Link href="/admin" className="text-gray-400 hover:text-white" aria-label="Zpět do adminu"><ArrowLeft size={18} /></Link>
        <Activity size={20} className="text-neon" />
        <h1 className="text-2xl font-bold text-white">Monitoring</h1>
        <button type="button" onClick={() => void load()} disabled={busy}
          className="ml-auto flex items-center gap-1.5 rounded-lg border border-line px-3 py-1.5 text-sm text-gray-300 hover:text-white disabled:opacity-50">
          <RefreshCw size={14} className={busy ? "animate-spin" : ""} /> Obnovit
        </button>
      </div>
      {err && <p role="alert" className="text-sm text-red-400">{err}</p>}
      {data ? <MonitorView data={data} events={events} filter={filter} onFilter={(f) => { setEvents(null); setFilter(f); }} now={now} />
        : !err && <div className="h-64 animate-pulse rounded-2xl border border-line bg-panel-2" />}
    </div>
  );
}
