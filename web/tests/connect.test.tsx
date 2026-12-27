import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { Connect } from "../src/features/connect/Connect";
import { connectAPI } from "../src/features/connect/api";
import { connectionFixture } from "../src/features/connect/mock";
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <I18nProvider>{children}</I18nProvider>
  </QueryClientProvider>
);
afterEach(() => vi.restoreAllMocks());
describe("connection states", () => {
  it("shows a loading state while recipes are pending", () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(connectAPI, "get").mockImplementation(() => new Promise(() => {}));
    render(<Connect nb="test" />, { wrapper });
    expect(document.querySelector(".loading")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Copy configuration" }),
    ).toBeNull();
  });
  it("shows an empty state without a copy action", async () => {
    vi.spyOn(connectAPI, "get").mockResolvedValue({
      ...connectionFixture("test"),
      recipes: [],
    });
    render(<Connect nb="test" />, { wrapper });
    expect(
      await screen.findByText("No connection recipes are available."),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Copy configuration" }),
    ).toBeNull();
  });
  it("offers retry when the connection endpoint fails", async () => {
    vi.spyOn(connectAPI, "get").mockRejectedValue(new Error("Unavailable"));
    render(<Connect nb="test" />, { wrapper });
    expect(await screen.findByText("Unavailable")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
  });
});
