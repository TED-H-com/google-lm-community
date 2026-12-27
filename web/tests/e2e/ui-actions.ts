import type { Page } from "@playwright/test";
export async function preference(
  page: Page,
  label: string,
  menu = "Notebook menu",
) {
  await page.getByRole("button", { name: menu, exact: true }).click();
  await page.getByRole("menuitemradio", { name: label, exact: true }).click();
}
export async function navigate(
  page: Page,
  label: string,
  menu = "Notebook menu",
) {
  if (page.viewportSize()!.width < 768) {
    await page
      .getByRole("button", { name: menu, exact: true })
      .click();
    await page.getByRole("menuitem", { name: label, exact: true }).click();
  } else await page.getByRole("link", { name: label, exact: true }).click();
}
