import { APIError } from "../../api/client";

/** Every code the archive endpoints (or this client) can report, each with a sentence in the catalogues. */
export const errorCodes = [
  "unauthorized",
  "forbidden",
  "csrf_rejected",
  "notebook_not_found",
  "restore_incomplete",
  "database_uninitialized",
  "database_needs_migration",
  "database_unreachable",
  "passphrase_too_short",
  "plain_credentials_refused",
  "notebook_not_empty",
  "restore_running",
  "migration_running",
  "notebook_not_prepared",
  "confirmation_mismatch",
  "archive_error",
  "archive_newer",
  "archive_damaged",
  "archive_truncated",
  "archive_wrong_passphrase",
  "archive_passphrase_required",
  "archive_not_encrypted",
  "archive_unsupported",
  "archive_too_large",
  "snapshot_too_old",
  "unsupported_column",
  "schema_mismatch",
  "restore_failed",
  "verification_failed",
  "network_error",
  "download_interrupted",
  "download_too_large",
  "upload_interrupted",
  "events_lost",
  "save_failed",
] as const;

export interface Problem {
  code: string;
  detail: string;
}

export function problemFrom(error: unknown): Problem {
  if (error instanceof APIError) {
    const code =
      error.code === "http_error" && error.status === 401
        ? "unauthorized"
        : error.code === "http_error" && error.status === 403
          ? "forbidden"
          : error.code === "http_error" && error.status === 413
            ? "archive_too_large"
            : error.code;
    return { code, detail: error.message };
  }
  return {
    code: "unknown",
    detail: error instanceof Error ? error.message : "",
  };
}

/** The catalogue key for a code; unknown codes fall back to a general sentence. */
export function errorKey(code: string) {
  return (errorCodes as readonly string[]).includes(code)
    ? `archive.error.${code}`
    : "archive.error.unknown";
}
