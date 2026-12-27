import { request, nbPath } from "../../api/client";
export interface Recipe {
  client: string;
  title: Record<"en" | "zh-Hant", string>;
  instructions: Record<"en" | "zh-Hant", string>;
  config: string;
}
export interface ConnectionHelp {
  notebook: string;
  mcp_url: string;
  openai_url: string;
  recipes: Recipe[];
}
export interface Passage {
  id: string;
  source_id: string;
  source_title: string | null;
  provenance: "original" | "derived";
  version: number;
  char_start: number;
  char_end: number;
  heading_path: string | null;
  page_from: number | null;
  text: string;
}
export const connectAPI = {
  get: (nb: string) => request<ConnectionHelp>(`${nbPath(nb)}/connect`),
  passage: (nb: string, id: string) =>
    request<{ passages: Passage[] }>(
      `${nbPath(nb)}/connect/passages/${encodeURIComponent(id)}`,
    ),
};
