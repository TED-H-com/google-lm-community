import { http, HttpResponse } from "msw";
import { mockRoot, page, problem } from "../../mocks/helpers";
import { data } from "../../mocks/data";
export const scope = "foundation";
const base = `${mockRoot}/notebooks/:nb/jobs`;
export const handlers = [
  http.get(base, ({ params, request }) =>
    page(data(String(params.nb)).jobs, request),
  ),
  http.get(`${base}/:id`, ({ params }) =>
    HttpResponse.json(
      data(String(params.nb)).jobs.find((j) => j.id === params.id),
    ),
  ),
  http.post(`${base}/:id/cancel`, ({ params }) => {
    const job = data(String(params.nb)).jobs.find((j) => j.id === params.id);
    if (!job) return problem(404, "not_found", "Job unavailable");
    job.state = "cancelled";
    return HttpResponse.json(job);
  }),
];
