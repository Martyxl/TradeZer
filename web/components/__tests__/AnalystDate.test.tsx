import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DataDate } from "@/components/valuation/AnalystPanel";

const NOW = Date.UTC(2026, 11, 3, 12);

describe("DataDate", () => {
  it("čerstvá data jen s datem, stará s upozorněním", () => {
    const { rerender, container } = render(<DataDate at="2026-12-02T23:30:00Z" now={NOW} />);
    expect(screen.getByText(/^data k /).textContent).not.toContain("pozastavena");
    rerender(<DataDate at="2026-11-09T23:29:00Z" now={NOW} />);
    expect(screen.getByText(/aktualizace pozastavena/)).toBeTruthy();
    rerender(<DataDate at={null} now={NOW} />);
    expect(container.textContent).toBe("");
  });
});
