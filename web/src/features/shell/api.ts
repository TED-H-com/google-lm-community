import { useQuery } from "@tanstack/react-query";
import { request, json } from "../../api/client";
import type { Session } from "../../api/types";
export const sessionAPI = {
  get: () => request<Session>("/session", { signal: AbortSignal.timeout(5000) }),
  signIn: (token: string) => request<Session>("/session", json({ token })),
  signOut: () => request<void>("/session", { method: "DELETE" }),
};
export function sessionPermissions(data?: Session | null) {
  if (!data) {
    return {
      session: undefined,
      isOwner: true,
      canRead: true,
      canWrite: true,
      canJobs: true,
      canTokens: true,
      notebook: null as string | null,
    };
  }
  const isOwner = Boolean(
    data.auth_disabled ||
      data.actor?.startsWith("user:") ||
      (!data.notebook && data.authenticated),
  );
  const scopes = Array.isArray(data.scopes) ? data.scopes : null;
  const has = (scope: string) =>
    isOwner || (scopes ? scopes.includes(scope) : Boolean(data.authenticated));
  return {
    session: data,
    isOwner,
    canRead: has("read"),
    canWrite: has("write"),
    canJobs: has("jobs"),
    canTokens: has("tokens"),
    notebook: data.notebook ?? null,
  };
}
export function usePermissions() {
  const { data } = useQuery<Session>({
    queryKey: ["session"],
    queryFn: sessionAPI.get,
    enabled: false,
  });
  return sessionPermissions(data);
}
