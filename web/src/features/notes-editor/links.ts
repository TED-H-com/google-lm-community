/** Citation ranges are Unicode code points, never JavaScript string offsets. */
export interface PassageLink {
  nb: string;
  source: string;
  version: number;
  start: number;
  end: number;
}
export function passageLink(p: PassageLink) {
  return `/n/${encodeURIComponent(p.nb)}/passage?source=${encodeURIComponent(p.source)}&version=${p.version}&start=${p.start}&end=${p.end}`;
}
export function parsePassageLink(value: string): PassageLink | null {
  try {
    const url = new URL(value, "https://notebook.invalid");
    if (!["http:", "https:"].includes(url.protocol)) return null;
    const path = url.pathname.match(/\/n\/([^/]+)\/passage$/);
    const source = url.searchParams.get("source");
    const values = ["version", "start", "end"].map((k) =>
      url.searchParams.get(k),
    );
    if (!path || !source || values.some((v) => v === null || !/^\d+$/.test(v)))
      return null;
    const [version, start, end] = values.map(Number);
    if (
      version < 1 ||
      end <= start ||
      !values.every((v) => Number.isSafeInteger(Number(v)))
    )
      return null;
    return { nb: decodeURIComponent(path[1]), source, version, start, end };
  } catch {
    return null;
  }
}
export const markdownLabel = (text: string) =>
  text.replace(/[\\[\]`*_]/g, "\\$&").replace(/\r?\n/g, " ");
export function quoteMarkdown(text: string, title: string, url: string) {
  return `${text
    .split("\n")
    .map((line) => `> ${line}`)
    .join("\n")}\n>\n> — [${markdownLabel(title)}](${url})\n`;
}
export const codePoints = (text: string) => Array.from(text).length;
