import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MonitorView } from "@/components/admin/MonitorView";
import { ago, byState, every, type Overview, type Proc } from "@/lib/monitor";

const NOW = Date.UTC(2026, 10, 30, 15);
const iso = (min: number) => new Date(NOW - min * 60_000).toISOString();
const proc = (o: Partial<Proc>): Proc => ({
  service: "x", name: "X", does: "dělá X", page: "Dashboard", every_min: 3, state: "ok", why: "V pořádku", last_ok: iso(2), last_error: null,
  last_stored: null, last_message: null, runs_24h: 5, changes_24h: 1, warnings_24h: 0, errors_24h: 0, activity: null, since: null, restarts: 0,
  mem_mb: null, next_run: null, ...o,
});
const data: Overview = {
  now: iso(0), quiet: false, stale: false, reported_at: iso(1), host: { load: 0.2, gpu_pct: 0, models: ["gpt-oss:120b"] }, totals: { ok: 1, error: 1, running: 1 },
  categories: [
    { key: "home", title: "Dashboard", datasets: [{ key: "news", page: "Zprávy", name: "Zprávy", last_at: iso(4), count_24h: 1234, detail: [{ label: "rss_nasdaq", value: "12 nových", at: iso(4) }] }],
      processes: [proc({ service: "refresh", name: "Stahování zpráv" }), proc({ service: "gamma", name: "Gamma expozice", state: "error", last_message: "Nestažen žádný instrument" }),
        proc({ service: "predictor", name: "Predikce", state: "running", activity: "vyhodnocuje 3 zprávy" })] },
    { key: "flow", title: "Order Flow", processes: [], datasets: [] },
  ],
};

describe("MonitorView", () => {
  it("ukáže, co běží, co má problém, i uložená data s rozpadem", () => {
    const onFilter = vi.fn();
    render(<MonitorView data={data} events={[]} filter={{ category: null, service: null, show: "changes" }} onFilter={onFilter} now={NOW} />);
    const sum = within(screen.getByRole("region", { name: "Souhrn" }));
    expect(sum.getByText("vyhodnocuje 3 zprávy")).toBeTruthy();
    fireEvent.click(sum.getByText("Nestažen žádný instrument"));
    expect(onFilter).toHaveBeenCalledWith({ category: null, service: "gamma", show: "errors" });
    fireEvent.click(screen.getByRole("button", { name: /Zprávy/ }));
    expect(screen.getByText("rss_nasdaq")).toBeTruthy();
    expect(screen.getByText(/tržní data zůstávají jen v prohlížeči/)).toBeTruthy();
    // chyba je v tabulce první
    const rows = within(screen.getByRole("region", { name: "Dashboard" })).getAllByRole("row");
    expect(rows[1].textContent).toContain("Gamma expozice");
  });

  it("filtr kategorie, sloučené záznamy a mlčící Spark", () => {
    render(<MonitorView data={{ ...data, stale: true, reported_at: null }} now={NOW} onFilter={() => {}}
      filter={{ category: "flow", service: null, show: "all" }}
      events={[{ id: 1, service: "gamma", name: "Gamma expozice", category: "home", page: "Dashboard", kind: "error", message: "403", at: iso(60), last_at: iso(5), count: 23, duration_s: null }]} />);
    expect(screen.queryByRole("region", { name: "Dashboard" })).toBeNull();
    expect(screen.getByText("chyba ×23")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("nikdy nepřišlo");
  });

  it("převody času a pořadí", () => {
    expect([ago(null, NOW), ago(iso(0), NOW), ago(iso(5), NOW), ago(iso(180), NOW), ago(iso(-30), NOW)]).toEqual(["nikdy", "právě teď", "před 5 min", "před 3 h", "za 30 min"]);
    expect([every(null), every(3), every(60), every(360), every(1440)]).toEqual(["na vyžádání", "každé 3 min", "každou hodinu", "každých 6 h", "denně"]);
    expect([proc({ state: "off" }), proc({ state: "ok" }), proc({ state: "error" })].sort(byState).map((p) => p.state)).toEqual(["error", "ok", "off"]);
  });
});
