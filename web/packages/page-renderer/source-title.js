function decodeUriPart(raw) {
  return raw.replace(/(?:%[0-9A-Fa-f]{2})+/g, (match) => {
    try {
      return decodeURIComponent(match);
    } catch {
      return match;
    }
  });
}

export function formatSourceTitle(source, untitled = "Untitled source") {
  const rawTitle = source?.title ?? source?.source_title;
  if (typeof rawTitle === "string" && rawTitle.trim()) return rawTitle.trim();
  const filename = source?.metadata?.filename ?? source?.filename;
  if (typeof filename === "string" && filename.trim()) return filename.trim();
  const uri =
    source?.origin_uri ??
    (typeof source?.metadata?.url === "string" ? source.metadata.url : null);
  if (typeof uri === "string" && uri.trim()) {
    const trimmed = uri.trim();
    try {
      const parsed = new URL(trimmed);
      const host = parsed.host;
      const pathname = decodeUriPart(parsed.pathname).replace(/\/+$/, "");
      const formatted = host
        ? `${host}${pathname}`
        : pathname.replace(/^\/+/, "")
          ? pathname
          : "";
      if (formatted) return formatted;
    } catch {
      const fallback = decodeUriPart(
        trimmed
          .replace(/[?#].*$/, "")
          .replace(/^[a-z][a-z0-9+.-]*:(?:\/\/)?/i, "")
          .replace(/^[^/?#]*@/, "")
          .replace(/\/+$/, ""),
      );
      if (fallback) return fallback;
    }
  }
  return untitled;
}
