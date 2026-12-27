import type { Citation, Message } from "../../api/types";
export type Format = "markdown" | "page" | "auto";
export interface PageMetadata {
  lang: "en" | "zh-TW";
  renderer_version: string;
  aliases: Record<
    string,
    Citation & {
      passage_hash?: string;
      fingerprint?: string;
      origin_uri?: string | null;
      metadata?: Record<string, unknown> | null;
    }
  >;
  warnings?: {
    line: number;
    message: string;
    suggestion?: string;
    rule?: string;
  }[];
  blocks?: { key: string; kind?: string; text?: string }[];
}
export interface PageMessageData
  extends Omit<Message, "format" | "page" | "provenance"> {
  format?: "markdown" | "page";
  page?: PageMetadata | null;
  provenance?: "original" | "derived";
}
export interface PageSummary {
  id: string;
  thread_id: string;
  title: string;
  created_at: string;
}
export interface PageEvent {
  event: string;
  data: {
    message?: PageMessageData;
    assistant_message?: PageMessageData;
    user_message?: Message;
    page?: PageMetadata;
    text?: string;
    status?: number;
    code?: string;
    detail?: string;
  };
}
