import { http, HttpResponse } from "msw";
import { mockRoot, page, problem } from "../../mocks/helpers";
import { data, id, now } from "../../mocks/data";
export const scope = "foundation";
const base = `${mockRoot}/notebooks/:nb/tokens`;
export const handlers = [
  http.get(base, ({ params, request }) =>
    page(data(String(params.nb)).tokens, request),
  ),
  http.post(base, async ({ params, request }) => {
    const input = (await request.json()) as { name: string; scopes: string[] };
    const record = {
      id: id(),
      ...input,
      created_at: now(),
      last_used_at: null,
      expires_at: null,
      revoked_at: null,
    };
    data(String(params.nb)).tokens.push(record);
    return HttpResponse.json(
      { token: `demo-${id()}-shown-once`, record },
      { status: 201 },
    );
  }),
  http.delete(`${base}/:id`, ({ params }) => {
    const token = data(String(params.nb)).tokens.find(
      (t) => t.id === params.id,
    );
    if (!token) return problem(404, "not_found", "Token unavailable");
    token.revoked_at = now();
    return HttpResponse.json(token);
  }),
];
