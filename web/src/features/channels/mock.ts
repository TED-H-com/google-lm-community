import { http, HttpResponse, delay } from "msw";
import { mockRoot } from "../../mocks/helpers";
import type { Account, Binding, Role } from "./api";
export const scope = "feature";
let scenario = "normal";
export function setChannelScenario(value: string) {
  scenario = value;
}
const accounts: Account[] = [
  {
    name: "research-bot",
    channel: "telegram",
    mode: "polling",
    healthy: null,
    bot_name: "research_bot",
  },
  {
    name: "lab-line",
    channel: "line",
    mode: "webhook",
    healthy: null,
    bot_name: "Research Lab",
  },
];
const records = new Map<string, Binding[]>();
const bindings = (nb: string) => {
  if (!records.has(nb))
    records.set(nb, [
      {
        id: "01CHANNELBINDING00000000001",
        account: "research-bot",
        channel: "telegram",
        chat_id: "12580321",
        chat_title: "研究小組 · Research group",
        role: "writer",
        language: "zh-Hant",
        last_activity: "2026-11-10T12:30:00Z",
        deliverable: true,
      },
      {
        id: "01CHANNELBINDING00000000002",
        account: "lab-line",
        channel: "line",
        chat_id: "C73e19",
        chat_title: "閱讀筆記",
        role: "reader",
        language: "zh-Hant",
        last_activity: null,
        deliverable: false,
      },
    ]);
  return records.get(nb)!;
};
const base = `${mockRoot}/notebooks/:nb/channels`;
export const handlers = [
  http.get(`${mockRoot}/channels/accounts`, async ({ request }) => {
    if (scenario === "loading") await delay(3000);
    if (scenario === "error" || scenario === "denied")
      return HttpResponse.json(
        {
          code: "channel_test",
          detail: scenario === "error" ? "Connection failed" : "Owner required",
        },
        { status: scenario === "error" ? 503 : 401 },
      );
    return HttpResponse.json({
      items:
        scenario === "empty"
          ? []
          : accounts.map((account) => ({
              ...account,
              healthy:
                new URL(request.url).searchParams.get("check") === "true"
                  ? true
                  : null,
            })),
      next_cursor: null,
    });
  }),
  http.get(base, ({ params }) =>
    HttpResponse.json({
      items: bindings(String(params.nb)),
      next_cursor: null,
    }),
  ),
  http.post(`${base}/pair`, () =>
    HttpResponse.json(
      {
        code: "demo-once-7Gv42x",
        message: "/pair demo-once-7Gv42x",
        expires_at: new Date(Date.now() + 900000).toISOString(),
      },
      { status: 201 },
    ),
  ),
  http.post(`${base}/bind`, async ({ params, request }) => {
    const body = (await request.json()) as {
      account: string;
      chat: string;
      role: Role;
    };
    const value: Binding = {
      id: `chat-${Date.now()}`,
      account: body.account,
      channel: accounts.find((a) => a.name === body.account)!.channel,
      chat_id: body.chat,
      chat_title: body.chat,
      role: body.role,
      language: "en",
      last_activity: null,
      deliverable: true,
    };
    bindings(String(params.nb)).push(value);
    return HttpResponse.json(value, { status: 201 });
  }),
  http.patch(`${base}/:id`, async ({ params, request }) => {
    const body = (await request.json()) as { role: Role };
    const value = bindings(String(params.nb)).find((b) => b.id === params.id)!;
    value.role = body.role;
    return HttpResponse.json(value);
  }),
  http.delete(`${base}/:id`, ({ params }) => {
    records.set(
      String(params.nb),
      bindings(String(params.nb)).filter((b) => b.id !== params.id),
    );
    return new HttpResponse(null, { status: 204 });
  }),
  http.post(`${base}/:id/test`, () =>
    HttpResponse.json(
      { id: "demo-notification", state: "queued" },
      { status: 202 },
    ),
  ),
];
