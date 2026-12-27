// @vitest-environment node
import { afterAll, assert, beforeAll, expect, it } from "vitest";
import { setupServer } from "msw/node";
import { json, nbPath, request } from "../src/api/client";
import { pagesAPI } from "../src/features/pages/api";
import { handlers } from "../src/features/pages/mock";
import type { PageEvent, PageMessageData } from "../src/features/pages/types";

const server = setupServer(...handlers);
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());

const question = "Compare urban shade approaches";

function expectPlainAnswer(message: PageMessageData | undefined) {
  assert.isDefined(message);
  expect(message).toMatchObject({
    status: "completed",
    format: "markdown",
    citations: [{ marker: 1 }],
  });
  expect(message.content).toContain("[1]");
  const start = Array.from(message.content.split("[1]")[0]).length;
  expect(message.markers).toEqual([{ marker: 1, start, end: start + 3 }]);
}

it("places the plain answer citation in the completed stream message", async () => {
  const events: PageEvent[] = [];
  await pagesAPI.send(
    "urban",
    question,
    "markdown",
    undefined,
    (event) => events.push(event),
    new AbortController().signal,
  );
  const started = events.find((e) => e.event === "message.started");
  expect(started?.data.assistant_message).toMatchObject({
    content: "",
    markers: [],
  });
  const completed = events.find((e) => e.event === "message.completed");
  expectPlainAnswer(completed?.data.message);
});

it("places the plain answer citation in the non-streamed reply", async () => {
  const reply = await request<{ assistant_message: PageMessageData }>(
    `${nbPath("urban")}/pages/answers`,
    json({ question, format: "markdown", stream: false }),
  );
  expectPlainAnswer(reply.assistant_message);
});
