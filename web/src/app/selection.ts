/** Shareable reading location, with no credentials or source text in the URL. */
import type { Citation } from "../api/types";
export function selection() {
  return new URLSearchParams(location.hash.slice(1));
}
export function select(values: Record<string, string | number | undefined>) {
  const params = selection();
  for (const [key, value] of Object.entries(values)) {
    if (value === undefined) params.delete(key);
    else params.set(key, String(value));
  }
  const hash = params.toString();
  history.replaceState(
    history.state,
    "",
    `${location.pathname}${location.search}${hash ? `#${hash}` : ""}`,
  );
}
export function selectedSource():
  { id: string; citation?: Citation } | undefined {
  const p = selection();
  const id = p.get("source");
  if (!id) return;
  const version = Number(p.get("version")),
    start = Number(p.get("start")),
    end = Number(p.get("end"));
  if (
    !p.has("start") ||
    !Number.isInteger(version) ||
    version < 1 ||
    !Number.isInteger(start) ||
    !Number.isInteger(end) ||
    start < 0 ||
    end <= start ||
    end - start > 200000
  )
    return { id };
  return {
    id,
    citation: {
      source_id: id,
      version,
      char_start: start,
      char_end: end,
      page_from: Number(p.get("page")) || null,
      page_to: null,
      heading_path: null,
      source_title: null,
      source_kind: "",
      provenance: "original",
      approved: false,
      marker: 1,
      chunk_id: "",
      quote: "",
      available: true,
    },
  };
}
