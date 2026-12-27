import { test, expect } from "../browser-fixtures";
import type { EventEmitter } from "node:events";

test("a refused navigation is never retried", async ({ page }) => {
  let attempts = 0;
  await page.route("**/__network_retry__/refused", (route) => {
    attempts++;
    return route.abort("connectionrefused");
  });
  await expect(page.goto("/__network_retry__/refused")).rejects.toThrow(
    "net::ERR_CONNECTION_REFUSED",
  );
  expect(attempts).toBe(1);
});

test("one navigation retry repairs a module request network-change event", async ({
  page,
}) => {
  let documents = 0;
  let modules = 0;
  await page.route("**/__network_retry__/index.html", (route) => {
    documents++;
    return route.fulfill({
      contentType: "text/html",
      body: '<script type="module" src="./module.js"></script>',
    });
  });
  await page.route("**/__network_retry__/module.js", async (route) => {
    modules++;
    if (modules === 1) {
      // Inject only Chromium's observed failure notification. Actual interfaces stay untouched.
      const request = route.request();
      const failure = request.failure;
      request.failure = () => ({ errorText: "net::ERR_NETWORK_CHANGED" });
      try {
        (page as unknown as EventEmitter).emit("requestfailed", request);
      } finally {
        request.failure = failure;
      }
    }
    await route.fulfill({
      contentType: "text/javascript",
      body: 'document.body.textContent="ready"',
    });
  });
  await page.goto("/__network_retry__/index.html");
  await expect(page.locator("body")).toHaveText("ready");
  expect(documents).toBe(2);
  expect(modules).toBe(2);
});
