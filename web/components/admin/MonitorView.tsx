"use client";

/** Monitoring procesů: souhrn, procesy a data podle kategorií menu, historie za 24 h. Bez načítání dat. */
import { useState } from "react";
import { ChevronDown, Cpu, Database, History } from "lucide-react";
import { ago, byState, every, KIND, STATE, type Category, type DataRow, type EventShow, type Overview, type Proc, type ProcEvent, type ProcState } from "@/lib/monitor";

const CHIPS: ProcState[] = ["running", "ok", "idle", "late", "error", "paused", "off", "unknown"];
const SHOW: { v: EventShow; label: string }[] = [{ v: "changes", label: "Změny a chyby" }, { v: "errors", label: "Jen problémy" }, { v: "all", label: "Vše" }];
const time = (iso: string) => new Date(iso).toLocaleString("cs-CZ", { day: "numeric", month: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });

export interface MonitorFilter { category: string | null; service: string | null; show: EventShow }

export function MonitorView({ data, events, filter, onFilter, now }: {
  data: Overview; events: ProcEvent[] | null; filter: MonitorFilter; onFilter: (f: MonitorFilter) => void; now: number;
}) {
  const cats = data.categories.filter((c) => !filter.category || c.key === filter.category);
  const all = data.categories.flatMap((c) => c.processes);
  const running = all.filter((p) => p.state === "running");
  const problems = all.filter((p) => p.state === "error" || p.state === "late");
  const title = filter.service ? all.find((p) => p.service === filter.service)?.name : data.categories.find((c) => c.key === filter.category)?.title;

  return (
    <div className="space-y-5">
      {data.stale && (
        <div role="alert" className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-[13px] text-amber-500">
          Spark se nehlásí ({data.reported_at ? `naposledy ${ago(data.reported_at, now)}` : "hlášení ještě nikdy nepřišlo"}).
          Stav procesů proto není známý, uložená data níže jsou aktuální z databáze.
        </div>
      )}
      {data.quiet && <p className="text-[12.5px] text-gray-400">Víkendový útlum: smyčky na Sparku stojí a hlásí se jednou za hodinu.</p>}

      <section className="rounded-2xl border border-line bg-panel-2 p-4" aria-label="Souhrn">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          {CHIPS.filter((s) => data.totals[s]).map((s) => (
            <span key={s} className={`flex items-center gap-1.5 text-[13px] ${STATE[s].cls}`}>
              <i className={`h-2 w-2 rounded-full ${STATE[s].dot}`} /> <b className="tabular-nums">{data.totals[s]}</b> {STATE[s].label}
            </span>
          ))}
          <span className="ml-auto flex flex-wrap items-center gap-x-3 text-[12px] tabular-nums text-gray-500">
            <Cpu size={13} />
            {data.host.load !== undefined && data.host.load !== null && <span>zátěž {data.host.load.toFixed(2)}</span>}
            {data.host.gpu_pct != null && <span>GPU {Math.round(data.host.gpu_pct)} %</span>}
            {data.host.mem_used_pct != null && <span>paměť {Math.round(data.host.mem_used_pct)} %</span>}
            {data.host.disk_used_pct != null && <span>disk {Math.round(data.host.disk_used_pct)} %</span>}
            {!!data.host.models?.length && <span>{data.host.models.join(", ")}</span>}
            {data.reported_at && <span>Spark {ago(data.reported_at, now)}</span>}
          </span>
        </div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <Highlight title="Právě pracuje" empty="Teď nic nepočítá." items={running} note={(p) => p.activity ?? p.does} onPick={(p) => onFilter({ ...filter, service: p.service })} />
          <Highlight title="Vyžaduje pozornost" empty="Žádný problém." items={problems} note={(p) => p.last_message && p.state === "error" ? p.last_message : p.why}
            onPick={(p) => onFilter({ ...filter, service: p.service, show: "errors" })} />
        </div>
      </section>

      <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Kategorie">
        {[{ key: null as string | null, title: "Vše" }, ...data.categories].map((c) => {
          const on = filter.category === c.key;
          return (
            <button key={c.key ?? "all"} type="button" role="radio" aria-checked={on} onClick={() => onFilter({ ...filter, category: c.key, service: null })}
              className={`rounded-full px-3 py-1 text-[12.5px] font-semibold ${on ? "bg-pill text-on-pill" : "border border-line text-gray-400 hover:text-white"}`}>{c.title}</button>
          );
        })}
      </div>

      {cats.map((c) => <CategoryBlock key={c.key} c={c} now={now} active={filter.service} onPick={(s) => onFilter({ ...filter, service: filter.service === s ? null : s })} />)}

      <section className="rounded-2xl border border-line bg-panel-2" aria-label="Historie">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-3">
          <History size={15} className="text-gray-400" />
          <h2 className="text-sm font-semibold text-white">Historie za 24 hodin{title ? ` · ${title}` : ""}</h2>
          {filter.service && <button type="button" className="text-[12px] text-gray-400 underline hover:text-white" onClick={() => onFilter({ ...filter, service: null })}>zrušit výběr</button>}
          <div className="ml-auto flex gap-0.5 rounded-lg border border-line p-0.5" role="radiogroup" aria-label="Co zobrazit">
            {SHOW.map((o) => (
              <button key={o.v} type="button" role="radio" aria-checked={filter.show === o.v} onClick={() => onFilter({ ...filter, show: o.v })}
                className={`rounded-md px-2 py-0.5 text-[11.5px] font-semibold ${filter.show === o.v ? "bg-pill text-on-pill" : "text-gray-400 hover:text-white"}`}>{o.label}</button>
            ))}
          </div>
        </div>
        {events === null ? <div className="h-24 animate-pulse" /> : events.length === 0 ? (
          <p className="px-4 py-6 text-center text-[13px] text-gray-500">{data.reported_at ? "Za posledních 24 hodin tu nic není." : "Historie začne, až se Spark poprvé ohlásí."}</p>
        ) : (
          <ul className="max-h-[560px] divide-y divide-line overflow-y-auto">
            {events.map((e) => (
              <li key={e.id} className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 px-4 py-2 text-[12.5px] md:grid-cols-[128px_200px_84px_1fr]">
                <time className="tabular-nums text-gray-500" dateTime={e.last_at}>{time(e.last_at)}</time>
                <span className="text-gray-200">{e.name} <span className="text-[11px] text-gray-500">{e.page}</span></span>
                <span className={KIND[e.kind].cls}>{KIND[e.kind].label}{e.count > 1 ? ` ×${e.count}` : ""}</span>
                <span className="min-w-0 break-words text-gray-300">{e.message}{e.duration_s != null && <span className="text-gray-500"> · {e.duration_s.toFixed(1)} s</span>}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function Highlight({ title, empty, items, note, onPick }: { title: string; empty: string; items: Proc[]; note: (p: Proc) => string; onPick: (p: Proc) => void }) {
  return (
    <div className="rounded-xl border border-line p-3">
      <h3 className="mb-1.5 text-[12px] font-semibold text-gray-400">{title}</h3>
      {items.length === 0 ? <p className="text-[12.5px] text-gray-500">{empty}</p> : (
        <ul className="space-y-1">
          {items.map((p) => (
            <li key={p.service}>
              <button type="button" onClick={() => onPick(p)} className="flex w-full items-baseline gap-2 text-left text-[12.5px] hover:text-white">
                <i className={`h-2 w-2 shrink-0 rounded-full ${STATE[p.state].dot}`} />
                <b className="shrink-0 text-gray-200">{p.name}</b>
                <span className="min-w-0 truncate text-gray-400" title={note(p)}>{note(p)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function CategoryBlock({ c, now, active, onPick }: { c: Category; now: number; active: string | null; onPick: (service: string) => void }) {
  return (
    <section className="rounded-2xl border border-line bg-panel-2" aria-label={c.title}>
      <h2 className="border-b border-line px-4 py-3 text-sm font-semibold text-white">{c.title}</h2>
      {c.processes.length + c.datasets.length === 0 && (
        <p className="px-4 py-4 text-[12.5px] text-gray-500">Tady na serveru nic neběží ani se neukládá: tržní data zůstávají jen v prohlížeči uživatele.</p>
      )}
      {c.processes.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] text-[12.5px]">
            <thead>
              <tr className="text-left text-[11px] text-gray-500">
                <th className="px-4 py-2 font-medium">Proces</th><th className="px-2 py-2 font-medium">Stav</th>
                <th className="px-2 py-2 font-medium">Naposledy</th><th className="px-2 py-2 font-medium">Má běžet</th>
                <th className="px-2 py-2 text-right font-medium" title="Běhy / z toho se změnou / varování / chyby">24 h</th>
                <th className="px-4 py-2 font-medium">Poslední výsledek</th>
              </tr>
            </thead>
            <tbody>
              {[...c.processes].sort(byState).map((p) => (
                <tr key={p.service} onClick={() => onPick(p.service)} aria-selected={active === p.service}
                  className={`cursor-pointer border-t border-line align-top hover:bg-raised ${active === p.service ? "bg-raised" : ""}`}>
                  <td className="px-4 py-2"><div className="font-semibold text-gray-200">{p.name}</div><div className="text-[11px] text-gray-500">{p.page} · {p.does}</div></td>
                  <td className="whitespace-nowrap px-2 py-2"><span className={`flex items-center gap-1.5 ${STATE[p.state].cls}`} title={p.why}><i className={`h-2 w-2 rounded-full ${STATE[p.state].dot}`} />{STATE[p.state].label}</span></td>
                  <td className="whitespace-nowrap px-2 py-2 tabular-nums text-gray-300">{ago(p.last_ok, now)}</td>
                  <td className="whitespace-nowrap px-2 py-2 text-gray-400">{every(p.every_min)}{p.next_run && <div className="text-[11px] text-gray-500">další {ago(p.next_run, now)}</div>}</td>
                  <td className="whitespace-nowrap px-2 py-2 text-right tabular-nums text-gray-400">
                    {p.runs_24h}<span className="text-gray-500"> / {p.changes_24h}</span>
                    {p.warnings_24h > 0 && <span className="text-amber-500"> / {p.warnings_24h}</span>}
                    {p.errors_24h > 0 && <span className="text-red-400"> / {p.errors_24h}</span>}
                  </td>
                  <td className="max-w-[320px] px-4 py-2 text-gray-400">{p.state === "running" && p.activity ? p.activity : p.last_message ?? p.why}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {c.datasets.length > 0 && (
        <div className="border-t border-line px-4 py-3">
          <h3 className="mb-2 flex items-center gap-1.5 text-[12px] font-semibold text-gray-400"><Database size={13} /> Uložená data</h3>
          <ul className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">{c.datasets.map((d) => <DataCard key={d.key} d={d} now={now} />)}</ul>
        </div>
      )}
    </section>
  );
}

function DataCard({ d, now }: { d: DataRow; now: number }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="rounded-xl border border-line px-3 py-2 text-[12.5px]">
      <button type="button" disabled={!d.detail.length} aria-expanded={open} onClick={() => setOpen(!open)} className="flex w-full items-baseline gap-2 text-left">
        <span className="min-w-0 flex-1"><b className="text-gray-200">{d.name}</b> <span className="text-[11px] text-gray-500">{d.page}</span></span>
        {d.detail.length > 0 && <ChevronDown size={13} className={`shrink-0 self-center text-gray-500 ${open ? "rotate-180" : ""}`} />}
      </button>
      <div className="mt-0.5 tabular-nums text-gray-400">naposledy {ago(d.last_at, now)} · za 24 h {d.count_24h.toLocaleString("cs-CZ")}</div>
      {open && (
        <ul className="mt-1.5 max-h-56 space-y-0.5 overflow-y-auto border-t border-line pt-1.5 text-[12px]">
          {d.detail.map((x) => (
            <li key={x.label} className="flex justify-between gap-2"><span className="min-w-0 truncate text-gray-300">{x.label}</span><span className="shrink-0 tabular-nums text-gray-500">{x.value} · {ago(x.at, now)}</span></li>
          ))}
        </ul>
      )}
    </li>
  );
}
