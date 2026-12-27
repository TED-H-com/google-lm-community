import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { render, screen, fireEvent, cleanup, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { APIError, request, json } from "../src/api/client";
import { I18nProvider } from "../src/app/i18n";
import { ThemeProvider } from "../src/app/theme";
import { Shell } from "../src/features/shell/Shell";
import { sessionAPI } from "../src/features/shell/api";
import { errorText } from "../src/components/ui";

vi.mock("@tanstack/react-router", async (original) => ({
  ...await original<typeof import("@tanstack/react-router")>(),
  useParams: () => ({}),
  Link: ({children, to}: {children: React.ReactNode; to: string}) => <a href={to}>{children}</a>,
}));
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

const owner = { authenticated: true, auth_disabled: false, actor: "user:owner", notebook: null, scopes: ["read", "write"] };

function FutureFeature() {
  const { t } = useTestTranslation();
  const [text, setText] = useState("");
  const [error, setError] = useState<unknown>();
  return <><label>Draft<input value={text} onChange={e => setText(e.target.value)} /></label>
    <button onClick={() => void request("/future-feature", json({text})).catch(setError)}>Save draft</button>
    {!!error && <p role="status">{errorText(error, t)}</p>}</>;
}
import { useI18n as useTestTranslation } from "../src/app/i18n";

it("classifies a valid-session 401 as permission refusal without remounting an arbitrary form", async () => {
  const session = vi.spyOn(sessionAPI, "get").mockResolvedValue(owner);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ code: "unauthorized", detail: "Owner required" }), { status: 401 })));
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><I18nProvider><ThemeProvider><Shell><FutureFeature /></Shell></ThemeProvider></I18nProvider></QueryClientProvider>);
  const input = await screen.findByLabelText("Draft");
  fireEvent.change(input, {target: {value: "Unsubmitted 😀𠮷 text"}});
  fireEvent.click(screen.getByRole("button", {name: "Save draft"}));
  await screen.findByText("This session does not have permission for this action.");
  expect(screen.getByLabelText("Draft")).toBe(input);
  expect(input).toHaveValue("Unsubmitted 😀𠮷 text");
  expect(screen.queryByLabelText("Access token")).not.toBeInTheDocument();
  expect(session).toHaveBeenCalledTimes(2);
});

it("keeps an arbitrary draft through a failed session check, retry, expiry, and signing back in", async () => {
  const session = vi.spyOn(sessionAPI, "get").mockResolvedValueOnce(owner).mockRejectedValueOnce(new TypeError("offline")).mockResolvedValue({ ...owner, authenticated: false });
  vi.spyOn(sessionAPI, "signIn").mockResolvedValue(owner);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({code: "unauthorized", detail: "Expired"}), {status:401})));
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><I18nProvider><ThemeProvider><Shell><FutureFeature /></Shell></ThemeProvider></I18nProvider></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Draft"), {target: {value: "Question before expiry 😀𠮷"}});
  fireEvent.click(screen.getByRole("button", {name: "Save draft"}));
  await screen.findByText("Cannot reach the server. Check your connection and try again.");
  fireEvent.click(screen.getByRole("button", {name: "Try again"}));
  fireEvent.change(await screen.findByLabelText("Access token"), {target: {value: "replacement"}});
  session.mockResolvedValue(owner);
  fireEvent.click(screen.getByRole("button", {name: "Sign in"}));
  await waitFor(() => expect(screen.getByLabelText("Draft")).toHaveValue("Question before expiry 😀𠮷"));
});

it("does not treat constructing a display-only 401 error as an HTTP request", async () => {
  const { setUnauthorizedHandler } = await import("../src/api/client");
  const handler = vi.fn();
  const detach = setUnauthorizedHandler(handler);
  new APIError(401, "unauthorized", "Stored message error");
  await Promise.resolve(); await Promise.resolve();
  detach();
  expect(handler).not.toHaveBeenCalled();
});


it("coalesces simultaneous transport failures into one session check", async () => {
  const { responseError, setUnauthorizedHandler } = await import("../src/api/client");
  let finish!: (authenticated: boolean) => void;
  const handler = vi.fn(() => new Promise<boolean>(resolve => { finish = resolve; }));
  const detach = setUnauthorizedHandler(handler);
  try {
    const errors = [responseError(401, "unauthorized", ""), responseError(401, "unauthorized", ""), responseError(401, "unauthorized", "")];
    await Promise.resolve();
    expect(handler).toHaveBeenCalledTimes(1);
    finish(true);
    for (const error of await Promise.all(errors)) expect(error).toMatchObject({status: 403, code: "insufficient_scope"});
  } finally { detach(); }
});
