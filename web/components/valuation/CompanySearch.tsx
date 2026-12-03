"use client";

/**
 * Přidání firmy do Radaru s našeptávačem: píšeš ticker nebo název, nabídka se ukazuje průběžně
 * (šipky + Enter, Esc zavře). Výběr z nabídky posílá přesný ticker, ne volný text.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Loader2, Search } from "lucide-react";
import { authHeaders } from "@/lib/auth";

export interface Suggestion {
  ticker: string; name: string; exchange: string | null;
  status: "in_radar" | "pending" | "unsupported" | "new";
}

export const SEARCH_DEBOUNCE_MS = 200;

const STATUS: Record<Suggestion["status"], { label: string; cls: string } | null> = {
  in_radar: { label: "v Radaru", cls: "border-[rgba(96,255,130,0.4)] text-neon-soft" },
  pending: { label: "počítá se", cls: "border-line-2 text-gray-300" },
  unsupported: { label: "nelze spočítat", cls: "border-amber-500/40 text-amber-500" },
  new: null,
};

export async function fetchSuggestions(q: string, signal?: AbortSignal): Promise<Suggestion[]> {
  const r = await fetch(`/api/valuation/search?q=${encodeURIComponent(q)}`, { headers: authHeaders(), cache: "no-store", signal });
  if (!r.ok) return [];
  return ((await r.json()).items ?? []) as Suggestion[];
}

export function CompanySearch({ onSubmit, busy, message }: {
  /** Vybraná firma (ticker) nebo volný text, když nic nevybral. */
  onSubmit: (pick: { ticker: string } | { query: string }) => Promise<boolean>;
  busy: boolean; message: string | null;
}) {
  const [q, setQ] = useState("");
  const [items, setItems] = useState<Suggestion[]>([]);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [loading, setLoading] = useState(false);
  const [searched, setSearched] = useState("");
  const listId = useId();
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const query = q.trim();
    if (!query) { setItems([]); setSearched(""); return; }
    const ctl = new AbortController();
    const t = setTimeout(() => {
      setLoading(true);
      fetchSuggestions(query, ctl.signal)
        .then((r) => { setItems(r); setActive(r.length ? 0 : -1); setSearched(query); })
        .catch(() => {})
        .finally(() => { if (!ctl.signal.aborted) setLoading(false); });
    }, SEARCH_DEBOUNCE_MS);
    return () => { clearTimeout(t); ctl.abort(); };
  }, [q]);

  useEffect(() => {
    const close = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);

  const pick = async (s: Suggestion) => {
    setOpen(false);
    setQ(`${s.ticker} · ${s.name}`);
    if (await onSubmit({ ticker: s.ticker })) { setQ(""); setItems([]); }
  };

  const submitText = async () => {
    const query = q.trim();
    if (!query) return;
    setOpen(false);
    if (await onSubmit({ query })) { setQ(""); setItems([]); }
  };

  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown" && items.length) { e.preventDefault(); setOpen(true); setActive((a) => (a + 1) % items.length); }
    else if (e.key === "ArrowUp" && items.length) { e.preventDefault(); setOpen(true); setActive((a) => (a <= 0 ? items.length - 1 : a - 1)); }
    else if (e.key === "Escape") setOpen(false);
    else if (e.key === "Enter") {
      e.preventDefault();
      if (open && active >= 0 && items[active] && searched === q.trim()) void pick(items[active]);
      else void submitText();
    }
  };

  const showList = open && q.trim().length > 0 && searched === q.trim();
  return (
    <div ref={box} className="flex flex-wrap items-center gap-2">
      <div className="relative min-w-[280px] flex-1">
        <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-gray-500" />
        <input value={q} role="combobox" aria-expanded={showList} aria-controls={listId} aria-autocomplete="list"
          aria-activedescendant={showList && active >= 0 ? `${listId}-${active}` : undefined}
          aria-label="Přidat firmu do Radaru" autoComplete="off" spellCheck={false}
          onChange={(e) => { setQ(e.target.value); setOpen(true); }} onFocus={() => setOpen(true)} onKeyDown={onKey}
          placeholder="Přidat firmu: ticker nebo název (např. KO, Coca-Cola)"
          className="w-full rounded-lg border border-line bg-sunken py-2 pl-8 pr-8 text-sm text-gray-200 placeholder-gray-600 focus:border-[#60ff82] focus:outline-none" />
        {loading && <Loader2 size={14} className="absolute right-3 top-1/2 -translate-y-1/2 animate-spin text-gray-500" />}
        {showList && (
          <ul id={listId} role="listbox" aria-label="Nalezené firmy"
            className="absolute left-0 right-0 top-full z-30 mt-1 max-h-80 overflow-y-auto rounded-xl border border-line-2 bg-dialog py-1 shadow-2xl">
            {items.length === 0 ? (
              <li className="px-3 py-2 text-[12.5px] text-gray-400">
                Nic nenalezeno. Hledáme mezi firmami, které podávají výkazy americké SEC; zahraniční firmy bez kotace v USA (např. Nestlé) Radar zatím nepokrývá.
              </li>
            ) : items.map((s, i) => {
              const st = STATUS[s.status];
              return (
                <li key={s.ticker} id={`${listId}-${i}`} role="option" aria-selected={i === active}
                  onMouseDown={(e) => { e.preventDefault(); void pick(s); }} onMouseEnter={() => setActive(i)}
                  className={`flex cursor-pointer items-center gap-2 px-3 py-1.5 text-[13px] ${i === active ? "bg-raised" : ""}`}>
                  <b className="w-16 shrink-0 font-mono text-white">{s.ticker}</b>
                  <span className="min-w-0 flex-1 truncate text-gray-300">{s.name}</span>
                  {s.exchange && <span className="shrink-0 text-[11px] text-gray-500">{s.exchange}</span>}
                  {st && <span className={`shrink-0 rounded-full border px-1.5 py-px text-[10.5px] ${st.cls}`}>{st.label}</span>}
                </li>
              );
            })}
          </ul>
        )}
      </div>
      <button type="button" onClick={() => (active >= 0 && items[active] && searched === q.trim() ? pick(items[active]) : submitText())}
        disabled={busy || !q.trim()}
        className="flex items-center gap-1.5 rounded-lg border border-[rgba(96,255,130,0.4)] bg-[rgba(96,255,130,0.12)] px-4 py-2 text-sm font-medium text-neon-soft hover:bg-[rgba(96,255,130,0.18)] disabled:opacity-50">
        {busy && <Loader2 size={14} className="animate-spin" />} Přidat
      </button>
      {message && <span className="text-xs text-gray-400">{message}</span>}
    </div>
  );
}
