import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { I18nProvider } from "../src/app/i18n";
import { System } from "../src/features/system/System";
import type { DoctorReport } from "../src/features/system/api";

it("renders and updates two same-id host checks without duplicate React keys", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {});
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  client.setQueryData(["session"], { authenticated: true, notebook: null });
  const report: DoctorReport = {
    ok: false,
    version: { version: "1", commit: "test", built_at: null },
    checked_at: "2026-01-01T00:00:00Z",
    duration_ms: 1,
    checks: ["worker", "models"].map((name) => ({
      id: "deadline",
      notebook: null,
      status: "warning",
      message: { en: `${name} deadline`, "zh-Hant": `${name} 檢查逾時` },
      metrics: {},
      action: null,
    })),
  };
  client.setQueryData(["system-doctor"], report);
  try {
    render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <System nb="urban" />
        </I18nProvider>
      </QueryClientProvider>,
    );
    expect(screen.getAllByText("worker deadline")).toHaveLength(2);
    expect(screen.getAllByText("models deadline")).toHaveLength(2);
    await act(async () => {
      client.setQueryData(["system-doctor"], {
        ...report,
        checks: report.checks.slice(1),
      });
    });
    await waitFor(() =>
      expect(screen.queryAllByText("worker deadline")).toHaveLength(0),
    );
    expect(screen.getAllByText("models deadline")).toHaveLength(2);
    expect(
      errors.mock.calls.filter((args) => String(args[0]).includes("same key")),
    ).toEqual([]);
  } finally {
    errors.mockRestore();
    client.clear();
  }
});
