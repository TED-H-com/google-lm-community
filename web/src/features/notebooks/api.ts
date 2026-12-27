import { request, json, nbPath, allPages } from "../../api/client";
import type {
  DatabaseInfo,
  Notebook,
  StorageStats,
  InitRequest,
  NotebookPatch,
  ProfileInfo,
  CloudDatabase,
} from "../../api/types";
export const notebookAPI = {
  list: () => allPages<DatabaseInfo>("/notebooks"),
  get: (nb: string) => request<Notebook>(nbPath(nb)),
  storage: () =>
    request<Record<string, StorageStats | null>>("/notebook-storage"),
  stats: (nb: string) => request<StorageStats>(`${nbPath(nb)}/stats`),
  init: (nb: string, value: InitRequest) =>
    request<Notebook>(`${nbPath(nb)}/init`, json(value)),
  migrate: (nb: string) => request(`${nbPath(nb)}/migrate`, { method: "POST" }),
  patch: (nb: string, value: NotebookPatch) =>
    request<Notebook>(nbPath(nb), json(value, "PATCH")),
  cloudProfiles: (opts?: { profile?: string; namesOnly?: boolean }) => {
    const q = new URLSearchParams();
    if (opts?.profile) q.set("profile", opts.profile);
    if (opts?.namesOnly) q.set("names_only", "true");
    return allPages<ProfileInfo>(`/cloud/profiles${q.size ? `?${q}` : ""}`);
  },
  cloudDatabases: (profile?: string, allCompartments = false) => {
    const q = new URLSearchParams();
    if (profile) q.set("profile", profile);
    if (allCompartments) q.set("all_compartments", "true");
    return allPages<CloudDatabase>(
      `/cloud/databases${q.size ? `?${q}` : ""}`,
    );
  },
  cloudStart: (nb: string) =>
    request<CloudDatabase>(`${nbPath(nb)}/cloud/start`, { method: "POST" }),
};
