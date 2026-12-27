import type { Notebook } from "./types";
/** Settings JSON is intentionally open-ended; models is owned by the answers API. */
export function notebookModels(notebook?: Notebook): Record<string, unknown> {
  const models = notebook?.settings?.models;
  return models && typeof models === "object" && !Array.isArray(models)
    ? (models as Record<string, unknown>)
    : {};
}
export function notebookModel(
  notebook: Notebook | undefined,
  slot: "chat" | "fast",
) {
  const value = notebookModels(notebook)[slot];
  return typeof value === "string" ? value : undefined;
}
