import { allPages, endpoint, json, nbPath, request } from "../../api/client";
import type { components } from "../../api/generated";

type Schemas = components["schemas"];
type WithDefaults<T, K extends keyof T> = Omit<T, K> & Partial<Pick<T, K>>;

export type Kind = Schemas["StudioKind"];
export type KindId = Kind["id"];
export type Parameters = WithDefaults<
  Schemas["Parameters-Input"],
  "length" | "focus" | "audience" | "instruction" | "tone" | "notify"
>;
export type Create = Omit<Schemas["Create"], "parameters"> & {
  parameters: Parameters;
};
export type Unit = Schemas["Unit"];
export type AudioInfo = Schemas["StudioAudioInfo"];
export type Summary = Schemas["StudioSummary"];
export type Artifact = Omit<
  Schemas["StudioArtifact"],
  "parameters" | "citations" | "markdown"
> & {
  parameters: Parameters;
  citations: NonNullable<Schemas["StudioArtifact"]["citations"]>;
  markdown?: string;
};
export type Estimate = Schemas["StudioEstimate"];
export type StudioSchedule = Omit<Schemas["StudioScheduleView"], "spec"> & {
  spec: WithDefaults<Schemas["ScheduleSpec"], "timezone">;
};
export type Template = Schemas["StudioTemplateView"];
export type SourceOption = Schemas["StudioSourceOption"];
export type SavedNote = Schemas["StudioSavedNote"];
export type ScheduleBody = WithDefaults<
  Omit<Schemas["ScheduleBody"], "spec">,
  "changed_only" | "enabled"
> & {
  spec: WithDefaults<Schemas["ScheduleSpec"], "timezone">;
};

export const root = (nb: string) => `${nbPath(nb)}/artifacts`;
export const studioAPI = {
  kinds: (nb: string) => allPages<Kind>(`${root(nb)}/kinds`),
  list: (nb: string) => allPages<Summary>(root(nb)),
  get: (nb: string, id: string) => request<Artifact>(`${root(nb)}/${id}`),
  estimate: (nb: string, body: Create) =>
    request<Estimate>(`${root(nb)}/estimate`, json(body)),
  make: (nb: string, body: Create, previous?: string) =>
    request<Artifact>(
      `${root(nb)}${previous ? `/${previous}/regenerate` : ""}`,
      json(body),
    ),
  action: (nb: string, id: string, action: string) =>
    request(`${root(nb)}/${id}/${action}`, json({})),
  remove: (nb: string, id: string, deleteSchedule = false) =>
    request(
      `${root(nb)}/${id}${deleteSchedule ? "?delete_schedule=true" : ""}`,
      { method: "DELETE" },
    ),
  sources: (nb: string) =>
    allPages<SourceOption>(`${root(nb)}/sources`),
  templates: (nb: string) => allPages<Template>(`${root(nb)}/templates`),
  saveTemplate: (nb: string, title: string, instruction: string) =>
    request<Template>(`${root(nb)}/templates`, json({ title, instruction })),
  schedule: (nb: string, id: string, body: ScheduleBody) =>
    request(`${root(nb)}/${id}/schedule`, json(body)),
  schedules: (nb: string) =>
    allPages<StudioSchedule>(`${root(nb)}/schedules`),
  updateSchedule: (nb: string, name: string, enabled: boolean) =>
    request<StudioSchedule>(
      `${root(nb)}/schedules/${encodeURIComponent(name)}`,
      { ...json({ enabled }), method: "PATCH" },
    ),
  removeSchedule: (nb: string, name: string) =>
    request(`${root(nb)}/schedules/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),
  getFeed: (nb: string) =>
    request<Schemas["StudioFeedToken"]>(`${root(nb)}/feed-token`),
  feed: (nb: string) =>
    request<Schemas["StudioFeedToken"]>(`${root(nb)}/feed-token`, json({})),
  audio: (nb: string, id: string) => endpoint(`${root(nb)}/${id}/audio`),
  export: (nb: string, id: string, format: string) =>
    endpoint(`${root(nb)}/${id}/export?format=${format}`),
};
