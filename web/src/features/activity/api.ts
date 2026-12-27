import { request, nbPath, allPages } from "../../api/client";
import type { Job } from "../../api/types";
export const jobAPI = {
  list: (nb: string) => allPages<Job>(`${nbPath(nb)}/jobs`),
  get: (nb: string, id: string) => request<Job>(`${nbPath(nb)}/jobs/${id}`),
  cancel: (nb: string, id: string) =>
    request<Job>(`${nbPath(nb)}/jobs/${id}/cancel`, { method: "POST" }),
};
