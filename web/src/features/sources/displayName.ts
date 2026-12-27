import type { Source } from "../../api/types";
import { formatSourceTitle } from "../../../packages/page-renderer/source-title.js";

export function sourceDisplayName(source: Source, fallback: string): string {
  return formatSourceTitle(source, fallback);
}
