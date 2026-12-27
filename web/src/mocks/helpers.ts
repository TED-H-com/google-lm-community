import { HttpResponse } from "msw";
export const page = <T>(items: T[], request: Request) => {
  const q = new URL(request.url).searchParams;
  const limit = Number(q.get("limit") ?? 50);
  const cursor = q.get("cursor");
  const index = cursor
    ? items.findIndex((x) => (x as { id?: string }).id === cursor) + 1
    : 0;
  const found = items.slice(index, index + limit);
  return HttpResponse.json({
    items: found,
    next_cursor:
      index + limit < items.length ? (found.at(-1) as { id: string }).id : null,
  });
};
export const problem = (status: number, code: string, detail: string) =>
  HttpResponse.json(
    { type: "about:blank", title: code, status, code, detail },
    { status, headers: { "Content-Type": "application/problem+json" } },
  );
export const mockRoot = "*/api/v1";
