import type { RequestHandler } from "msw";
const modules = import.meta.glob<{ handlers: RequestHandler[]; scope: string }>(
  "../features/*/mock.ts",
  { eager: true },
);
export function handlers(mode = "all") {
  return Object.values(modules)
    .filter((m) => mode === "all" || mode === "on" || m.scope === "feature")
    .flatMap((m) => m.handlers);
}
