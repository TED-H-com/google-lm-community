import { request, json, nbPath, allPages } from "../../api/client";
import type { AccessToken, CreatedToken } from "../../api/types";
export const tokenAPI = {
  list: (nb: string) => allPages<AccessToken>(`${nbPath(nb)}/tokens`),
  create: (nb: string, name: string, scopes: string[]) =>
    request<CreatedToken>(`${nbPath(nb)}/tokens`, json({ name, scopes })),
  revoke: (nb: string, id: string) =>
    request<AccessToken>(`${nbPath(nb)}/tokens/${id}`, { method: "DELETE" }),
};
