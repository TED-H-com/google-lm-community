import { test, expect } from "../browser-fixtures";
test("production chunks bootstrap and feature routes resolve", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/api/v1/**", (route) => {
    const url = new URL(route.request().url());
    const body = url.pathname.endsWith("/session")
      ? {
          authenticated: true,
          auth_disabled: true,
          actor: "user:local",
          notebook: null,
          scopes: ["read", "write", "jobs", "tokens", "joplin"],
        }
      : url.pathname.endsWith("/notebook-storage")
        ? {}
        : { items: [], next_cursor: null };
    return route.fulfill({
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  await page.goto(`http://127.0.0.1:${process.env.GLM_PRODUCTION_PORT}`);
  await expect(
    page.getByRole("heading", { name: "Your notebooks" }),
  ).toBeVisible();
  await expect(
    page.getByText("No databases registered", { exact: true }),
  ).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  expect(
    await page.evaluate(() =>
      [...document.fonts]
        .filter((font) => font.status === "loaded")
        .map((font) => font.family),
    ),
  ).toContain("Inter");
  expect(errors).toEqual([]);
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
});
