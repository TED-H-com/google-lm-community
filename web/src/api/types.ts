/** Public aliases stay stable; HTTP DTOs come from the merged server's OpenAPI. */
import type { components } from "./generated";
type Schemas = components["schemas"];
export type Notebook = Schemas["Notebook"];
export type DatabaseInfo = Schemas["DatabaseInfo"];
export type ProfileInfo = Schemas["ProfileInfo"];
export type CloudDatabase = Schemas["CloudDatabase"];
export type StorageStats = Schemas["StorageStats"];
export type Job = Schemas["Job"];
export type AccessToken = Schemas["AccessToken"];
export type CreatedToken = Schemas["CreatedToken"];
export type NotebookPatch = Schemas["NotebookPatch"];
export type InitRequest = Schemas["InitRequest"];
export type Session = Schemas["SessionInfo"];
export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}
export type Source = Schemas["SourceView"];
export type Provenance = Source["provenance"];
export type Chunk = Schemas["ChunkView"];
export type SourceRef = Schemas["SourceRef"];
export type Citation = Schemas["Citation"];
export type Thread = Schemas["Thread"];
export type Message = Schemas["Message"];
export type Model = Schemas["ModelInfo"];
export type Models = Schemas["ModelList"];
export type ContentRange = Schemas["ContentView"];
export type Version = Schemas["VersionView"];
// openapi-typescript makes defaulted properties required for response convenience.
// These defaults may be omitted in requests, exactly as the OpenAPI required list says.
type WithDefaults<T, K extends keyof T> = Omit<T, K> & Partial<Pick<T, K>>;
export type SourceInput = WithDefaults<
  Schemas["SourceBody"],
  "media_type" | "provenance"
>;
export type SourcePatch = Schemas["PatchBody"];
export type SourceResult = Schemas["CreatedSource"];
export type SearchRequest = WithDefaults<
  Schemas["SearchRequest"],
  "k" | "mode" | "include_derived" | "include_curated" | "expand" | "expand_neighbors"
>;
export type SearchResult = Omit<
  Schemas["SearchResult"],
  "planning" | "timing_ms"
> & {
  planning?: Planning | null;
  timing_ms: SearchTiming;
};
/** OpenAPI currently exposes arbitrary objects for planning/timing and SSE payloads. */
export interface SearchTiming {
  embedding_ms: number;
  session_warmup_ms: number;
  search_ms: number;
  total_ms: number;
  planning_ms?: number;
}
export type SendMessage = WithDefaults<
  Schemas["MessageRequest"],
  "context_mode" | "format" | "stream"
>;
// SSE payloads and search planning currently have no typed OpenAPI schema.
export interface Planning {
  query: string;
  translation: string | null;
  status: "expanded" | "skipped" | "fallback";
  reason: string | null;
  timing_ms: number;
}
export interface Retrieval {
  mode: "retrieval" | "full";
  query: string;
  queries?: string[];
  planning?: Planning | null;
  passages: {
    marker: number;
    chunk_id: string;
    source: SourceRef;
    heading_path: string | null;
    page_from: number | null;
    preview: string;
    score: number;
  }[];
}
export interface AnswerProgress {
  stage: "planning" | "searching" | "writing";
  elapsed_ms: number;
}
export type StreamEvent =
  | { event: "message.started"; data: Schemas["Exchange"] }
  | { event: "retrieval"; data: Retrieval }
  | { event: "progress"; data: AnswerProgress }
  | { event: "delta"; data: { text: string } }
  | { event: "message.completed"; data: { message: Message } }
  | { event: "thread.updated"; data: { thread: Thread } }
  | {
      event: "error";
      data: { status: number; code: string; detail: string; message?: Message };
    };
