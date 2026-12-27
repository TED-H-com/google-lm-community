import {
  test as base,
  type APIRequestContext,
  type Page,
  type TestInfo,
} from "@playwright/test";
import { retryNavigation, retryNetworkChanged } from "./network-retry";

export * from "@playwright/test";

export const test = base.extend({
  context: async ({ context }, run, info) => {
    const note = () => report(info);
    const prepare = (page: Page) => {
      const goto = page.goto.bind(page);
      const reload = page.reload.bind(page);
      page.goto = (...args) => retryNavigation(page, () => goto(...args), note);
      page.reload = (...args) =>
        retryNavigation(page, () => reload(...args), note);
    };
    wrapRequests(context.request, note);
    context.pages().forEach(prepare);
    context.on("page", prepare);
    await run(context);
    context.off("page", prepare);
  },
  request: async ({ request }, run, info) => {
    wrapRequests(request, () => report(info));
    await run(request);
  },
});

function report(info: TestInfo) {
  const at = new Date().toISOString();
  info.annotations.push({
    type: "network-change-retry",
    description: `Retried one operation at ${at}`,
  });
  console.info(
    "GLM_NETWORK_CHANGED_RETRY",
    JSON.stringify({ at, test: info.title }),
  );
}

function wrapRequests(request: APIRequestContext, note: () => void) {
  // get/post/etc. delegate to fetch, so there is exactly one retry boundary.
  const fetch = request.fetch.bind(request);
  request.fetch = (...args) => retryNetworkChanged(() => fetch(...args), note);
}
