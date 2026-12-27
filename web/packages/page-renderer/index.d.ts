export interface RenderError {
  line: number;
  component: string;
  message: string;
  example: string;
}
export interface PageCitation {
  marker: number;
  source_id: string;
  source_title: string | null;
  title?: string | null;
  origin_uri?: string | null;
  metadata?: Record<string, unknown> | null;
  version: number;
  char_start: number;
  char_end: number;
  quote: string;
  provenance: string;
  heading_path?: string | null;
}
export function formatSourceTitle(
  source:
    | {
        title?: string | null;
        source_title?: string | null;
        metadata?: Record<string, unknown> | null;
        origin_uri?: string | null;
        filename?: string | null;
      }
    | null
    | undefined,
  untitled?: string,
): string;
export interface RenderInput {
  draft: string;
  citations?: Record<string, PageCitation>;
  options?: {
    lang?: "en" | "zh-TW";
    mode?: "light" | "dark";
    theme?: "workspace" | "paper";
    template?: "doc" | "sheet";
    parentOrigin?: string;
    renderId?: string;
    feedback?: boolean;
    evidence?: "grounded" | "partial" | "none" | null;
    gap?: string | null;
    tokensCss?: string;
    notice?: string;
  };
}
export type BlockKind = "prose" | "structure" | "diagram";
export interface ProseUnit {
  panel: string;
  block_key: string;
  text: string;
  aliases: string[];
}
export type RenderResult =
  | {
      ok: true;
      html: string;
      csp: string;
      renderer_version: string;
      warnings: unknown[];
      used: string[];
      blocks: { key: string; kind: BlockKind; text: string }[];
      prose_units: ProseUnit[];
      ms: number;
    }
  | { ok: false; errors: RenderError[] };
export function render(input: RenderInput): RenderResult;
export function stablePrefix(source: string): string;
export function verifyBody(mainHtml: string): string | null;
export const ALLOWED_ELEMENTS: Map<string, Set<string>>;
export const SCRIPT_HASH: string;
export const VERSION: string;
export const CSP: string;
