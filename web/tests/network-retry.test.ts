import { EventEmitter } from "node:events";
import { describe, expect, it, vi } from "vitest";
import { retryNavigation, retryNetworkChanged } from "./network-retry";

describe("browser network-change retry", () => {
  it("retries exactly the reported error once", async () => {
    const call = vi
      .fn()
      .mockRejectedValueOnce(
        new Error("page.goto: net::ERR_NETWORK_CHANGED at http://127.0.0.1"),
      )
      .mockResolvedValue("loaded");
    const note = vi.fn();
    expect(await retryNetworkChanged(call, note)).toBe("loaded");
    expect(call).toHaveBeenCalledTimes(2);
    expect(note).toHaveBeenCalledTimes(1);
  });

  it.each([
    "net::ERR_FAILED",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_ABORTED",
    "net::ERR_NETWORK_CHANGED_EXTRA",
    "Timeout 30000ms exceeded",
    "HTTP 503",
  ])("does not retry %s", async (message) => {
    const error = new Error(message);
    const call = vi.fn().mockRejectedValue(error);
    const note = vi.fn();
    await expect(retryNetworkChanged(call, note)).rejects.toBe(error);
    expect(call).toHaveBeenCalledTimes(1);
    expect(note).not.toHaveBeenCalled();
  });

  it("propagates the second failure without a third attempt", async () => {
    const error = new Error("net::ERR_NETWORK_CHANGED");
    const call = vi.fn().mockRejectedValue(error);
    await expect(retryNetworkChanged(call, vi.fn())).rejects.toBe(error);
    expect(call).toHaveBeenCalledTimes(2);
  });

  it("retries one navigation when several module requests fail together", async () => {
    const page = new EventEmitter();
    const call = vi.fn(async () => {
      if (call.mock.calls.length === 1) {
        for (let i = 0; i < 9; i++) {
          page.emit("requestfailed", {
            failure: () => ({ errorText: "net::ERR_NETWORK_CHANGED" }),
          });
        }
      }
      return 200;
    });
    expect(await retryNavigation(page as never, call, vi.fn())).toBe(200);
    expect(call).toHaveBeenCalledTimes(2);
    expect(page.listenerCount("requestfailed")).toBe(0);
  });

  it("does not retry a navigation that also has a different request failure", async () => {
    const page = new EventEmitter();
    const call = vi.fn(async () => {
      for (const errorText of ["net::ERR_NETWORK_CHANGED", "net::ERR_FAILED"]) {
        page.emit("requestfailed", { failure: () => ({ errorText }) });
      }
      return 200;
    });
    await expect(retryNavigation(page as never, call, vi.fn())).rejects.toThrow(
      "Navigation requests failed for multiple reasons",
    );
    expect(call).toHaveBeenCalledTimes(1);
    expect(page.listenerCount("requestfailed")).toBe(0);
  });
});
