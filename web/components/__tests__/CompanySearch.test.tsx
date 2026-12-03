import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CompanySearch, SEARCH_DEBOUNCE_MS, type Suggestion } from "@/components/valuation/CompanySearch";

const KO: Suggestion = { ticker: "KO", name: "Coca Cola Co.", exchange: "NYSE", status: "in_radar" };
const COKE: Suggestion = { ticker: "COKE", name: "Coca-Cola Consolidated, Inc.", exchange: "Nasdaq", status: "new" };

function mockFetch(items: Suggestion[]) {
  const f = vi.fn(async (_url: string) => ({ ok: true, json: async () => ({ items }) }));
  vi.stubGlobal("fetch", f);
  return f;
}

async function type(text: string) {
  fireEvent.change(screen.getByRole("combobox"), { target: { value: text } });
  await act(async () => { await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS + 10); });
}

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe("CompanySearch", () => {
  it("našeptává po krátké pauze a výběr posílá přesný ticker", async () => {
    const f = mockFetch([KO, COKE]);
    const onSubmit = vi.fn(async () => true);
    render(<CompanySearch onSubmit={onSubmit} busy={false} message={null} />);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "Coc" } });
    await type("Cocacola");
    expect(f).toHaveBeenCalledTimes(1);                         // jen jeden dotaz po dopsání
    expect(String(f.mock.calls[0][0])).toContain("q=Cocacola");
    expect(screen.getAllByRole("option")).toHaveLength(2);
    expect(screen.getByText("v Radaru")).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "ArrowDown" });
    await act(async () => { fireEvent.keyDown(screen.getByRole("combobox"), { key: "Enter" }); });
    expect(onSubmit).toHaveBeenCalledWith({ ticker: "COKE" });
  });

  it("klik na nabídku i prázdný výsledek s vysvětlením", async () => {
    mockFetch([KO]);
    const onSubmit = vi.fn(async () => true);
    render(<CompanySearch onSubmit={onSubmit} busy={false} message={null} />);
    await type("ko");
    await act(async () => { fireEvent.mouseDown(screen.getByRole("option")); });
    expect(onSubmit).toHaveBeenCalledWith({ ticker: "KO" });
    mockFetch([]);
    await type("Nestle");
    expect(screen.getByRole("listbox").textContent).toContain("Nestlé");
    fireEvent.keyDown(screen.getByRole("combobox"), { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});
