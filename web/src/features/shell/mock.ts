import { http, HttpResponse } from "msw";
import { mockRoot, problem } from "../../mocks/helpers";
import {
  OWNER_SCOPES,
  signedIn,
  sessionNotebook,
  sessionScopes,
  setSignedIn,
  reset,
} from "../../mocks/data";
export const scope = "foundation";
function sessionResponse() {
  return {
    authenticated: signedIn,
    auth_disabled: false,
    actor: signedIn
      ? sessionNotebook
        ? "token:notebook"
        : "user:owner"
      : null,
    notebook: signedIn ? sessionNotebook : null,
    scopes: signedIn ? sessionScopes : [],
  };
}
export const handlers = [
  http.get(`${mockRoot}/health`, () => HttpResponse.json({ status: "ok" })),
  http.get(`${mockRoot}/session`, () => HttpResponse.json(sessionResponse())),
  http.post(`${mockRoot}/session`, async ({ request }) => {
    const { token } = (await request.json()) as { token: string };
    if (token === "invalid" || token === "wrong")
      return problem(401, "unauthorized", "Invalid access token");
    if (token === "reader" || token === "demo-urban-read") {
      setSignedIn(true, "urban", ["read"]);
    } else if (
      token === "writer" ||
      token === "notebook" ||
      token === "demo-urban-write"
    ) {
      setSignedIn(true, "urban", ["read", "write"]);
    } else if (token.startsWith("reader:")) {
      setSignedIn(true, token.slice("reader:".length), ["read"]);
    } else if (token.startsWith("writer:")) {
      setSignedIn(true, token.slice("writer:".length), ["read", "write"]);
    } else {
      setSignedIn(true, null, OWNER_SCOPES);
    }
    return HttpResponse.json(sessionResponse());
  }),
  http.delete(`${mockRoot}/session`, () => {
    setSignedIn(false);
    return new HttpResponse(null, { status: 204 });
  }),
  http.post(`${mockRoot}/__mock/reset`, () => {
    reset();
    return new HttpResponse(null, { status: 204 });
  }),
];
