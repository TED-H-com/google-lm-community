import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRouter,
} from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { afterAll, afterEach, beforeAll, expect, it, vi } from "vitest";
import { I18nProvider } from "../../app/i18n";
import { handlers } from "../../mocks/handlers";
import { Notebooks } from "./Notebooks";

const server = setupServer(...handlers());
const api = "http://mock/api/v1";
const paid = {
  type: "urn:google-lm:cloud:paid-start-refused",
  title: "Cloud start failed",
  status: 409,
  detail:
    "Database is not Always Free; pass --allow-paid or allow_paid=true to start it / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true",
  code: "cloud_start_failed",
};
const failure = {
  type: "about:blank",
  title: "Cloud start failed",
  status: 409,
  detail:
    "Cloud operation failed; check the server log. / 雲端作業失敗，請查看伺服器日誌。",
  code: "cloud_start_failed",
};

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
  // jsdom's timeout signal comes from a different realm than fetch.
  vi.spyOn(AbortSignal, "timeout").mockReturnValue(
    undefined as unknown as AbortSignal,
  );
  await fetch(`${api}/session`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: "owner" }),
  });
});
afterEach(() => {
  server.resetHandlers();
  sessionStorage.clear();
  localStorage.clear();
});
afterAll(() => {
  server.close();
  vi.restoreAllMocks();
});

function showNotebooks() {
  localStorage.setItem("glm.language", "en");
  const router = createRouter({
    routeTree: createRootRoute({ component: Notebooks }),
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <I18nProvider>
        <RouterProvider router={router} />
      </I18nProvider>
    </QueryClientProvider>,
  );
}

async function refuseStart(problem: typeof paid) {
  server.use(
    http.post(`${api}/notebooks/archive/cloud/start`, () =>
      HttpResponse.json(problem, {
        status: 409,
        headers: { "Content-Type": "application/problem+json" },
      }),
    ),
  );
  const view = showNotebooks();
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  return view;
}

const confirmation = /glm cloud start archive --allow-paid/;

it("shows the paid start command for the owner's 409 refusal", async () => {
  await refuseStart(paid);
  expect(await screen.findByText(confirmation)).toBeInTheDocument();
});

it("keeps the paid start instruction after redaction and reload", async () => {
  const view = await refuseStart({
    ...paid,
    detail:
      "Database is not ***; pass --allow-paid or allow_paid=true to start it / 資料庫不屬於 ***；若要啟動，請加上 --allow-paid 或設定 allow_paid=true",
  });
  expect(await screen.findByText(confirmation)).toBeInTheDocument();
  view.unmount();
  showNotebooks();
  expect(await screen.findByText(confirmation)).toBeInTheDocument();
});

it("shows only the ordinary retry hint for a provider failure", async () => {
  await refuseStart(failure);
  expect(await screen.findByText(/Check the cloud status/)).toBeInTheDocument();
  expect(screen.queryByText(confirmation)).not.toBeInTheDocument();
});

it("prefers a specific problem type over a matching sentence", async () => {
  await refuseStart({ ...paid, type: "urn:example:other-conflict" });
  expect(await screen.findByText(/Check the cloud status/)).toBeInTheDocument();
  expect(screen.queryByText(confirmation)).not.toBeInTheDocument();
});
