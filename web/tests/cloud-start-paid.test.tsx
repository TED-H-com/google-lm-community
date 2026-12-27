import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { setupServer } from "msw/node";
import { I18nProvider } from "../src/app/i18n";
import { handlers } from "../src/mocks/handlers";
import { Notebooks } from "../src/features/notebooks/Notebooks";

const server = setupServer(...handlers());
const api = "http://mock/api/v1";
const paidDetail =
  "Database is not Always Free; pass --allow-paid or allow_paid=true to start it / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true";
const english =
  "This database is not Always Free. Starting it needs glm cloud start archive --allow-paid.";
const chinese =
  "此資料庫不是 Always Free。啟動它需要 glm cloud start archive --allow-paid。";

function renderNotebooks() {
  const root = createRootRoute();
  const index = createRoute({
    getParentRoute: () => root,
    path: "/",
    component: Notebooks,
  });
  const cloud = createRoute({
    getParentRoute: () => root,
    path: "/cloud",
    component: () => null,
  });
  const notebook = createRoute({
    getParentRoute: () => root,
    path: "/n/$nb",
    component: () => null,
  });
  const settings = createRoute({
    getParentRoute: () => root,
    path: "/n/$nb/settings",
    component: () => null,
  });
  const router = createRouter({
    routeTree: root.addChildren([index, cloud, notebook, settings]),
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <RouterProvider router={router} />
      </I18nProvider>
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  server.listen({ onUnhandledRequest: "error" });
  // jsdom's fetch rejects a timeout signal created in another realm.
  AbortSignal.timeout = () => undefined as unknown as AbortSignal;
});
afterAll(() => server.close());
afterEach(async () => {
  localStorage.clear();
  sessionStorage.clear();
  await fetch(`${api}/__mock/cloud-start-mode`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ slug: "archive", mode: "succeed" }),
  });
  await fetch(`${api}/__mock/reset`, { method: "POST" });
});

describe("Always Free cloud start refusal", () => {
  it("shows the command in English and Traditional Chinese and posts without allow_paid", async () => {
    const posted: string[] = [];
    server.events.on("request:start", ({ request }) => {
      if (request.method === "POST" && request.url.includes("/cloud/start"))
        posted.push(request.url);
    });
    await fetch(`${api}/session`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: "owner" }),
    });
    await fetch(`${api}/__mock/cloud-start-mode`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        slug: "archive",
        mode: "fail",
        targetState: "STOPPED",
        detail: paidDetail,
      }),
    });

    localStorage.setItem("glm.language", "en");
    const englishView = renderNotebooks();
    fireEvent.click(await screen.findByRole("button", { name: "Start" }));
    expect(await screen.findByText(english)).toBeInTheDocument();
    expect(posted.some((url) => url.includes("/notebooks/archive/cloud/start"))).toBe(
      true,
    );
    expect(posted.every((url) => !url.includes("allow_paid"))).toBe(true);

    englishView.unmount();
    localStorage.setItem("glm.language", "zh-Hant");
    renderNotebooks();
    expect(await screen.findByText(chinese)).toBeInTheDocument();
  });
});
