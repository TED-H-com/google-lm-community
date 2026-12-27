import { Component, useRef, useState, type ErrorInfo, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import * as Dialog from "@radix-ui/react-dialog";
import * as Tooltip from "@radix-ui/react-tooltip";
import * as Menu from "@radix-ui/react-dropdown-menu";
import {
  CloseIcon,
  MoreHorizontalIcon,
  DoneIcon,
  WarningIcon,
  LoadingIcon,
  InfoIcon,
} from "@blocksuite/icons/rc";
import { formatSourceTitle } from "../../packages/page-renderer/source-title.js";
import { APIError } from "../api/client";
import { useI18n } from "../app/i18n";
import { toast } from "./toasts";
export interface SourceTitleLike {
  title?: string | null;
  source_title?: string | null;
  metadata?: Record<string, unknown> | null;
  origin_uri?: string | null;
}
export function sourceTitle(
  source: SourceTitleLike | null | undefined,
  t: (key: string) => string,
): string {
  return formatSourceTitle(source, t("sources.untitled"));
}
export function IconButton({
  label,
  children,
  ...props
}: {
  label: string;
  children: ReactNode;
} & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <Tooltip.Provider>
      <Tooltip.Root>
        <Tooltip.Trigger asChild>
          <button
            {...props}
            className={`icon-button ${props.className ?? ""}`}
            aria-label={label}
          >
            {children}
          </button>
        </Tooltip.Trigger>
        <Tooltip.Portal>
          <Tooltip.Content className="tooltip" sideOffset={4}>
            {label}
          </Tooltip.Content>
        </Tooltip.Portal>
      </Tooltip.Root>
    </Tooltip.Provider>
  );
}
const FOCUSABLE =
  "a[href], button:not([disabled]), input:not([disabled]):not([type='hidden']), select:not([disabled]), textarea:not([disabled]), [contenteditable=''], [contenteditable='true'], [tabindex]:not([tabindex='-1'])";
function canRestoreFocus(element: HTMLElement | null): element is HTMLElement {
  if (!element?.isConnected || element.hasAttribute("disabled")) return false;
  if (element.hasAttribute("data-radix-focus-guard")) return false;
  if (element.closest("[hidden], [aria-hidden='true']")) return false;
  if (element.tabIndex < 0) return false;
  for (let node: HTMLElement | null = element; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.display === "none" || style.visibility === "hidden") return false;
  }
  return true;
}
function focusableElements() {
  return [...document.querySelectorAll<HTMLElement>(FOCUSABLE)].filter(canRestoreFocus);
}
export function Modal({
  title,
  description,
  open,
  onOpenChange,
  children,
}: {
  title: string;
  description?: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
}) {
  const { t } = useI18n();
  const opener = useRef<HTMLElement | null>(null);
  const before = useRef<HTMLElement[]>([]);
  const after = useRef<HTMLElement[]>([]);
  const wasOpen = useRef(false);
  if (open && !wasOpen.current && typeof document !== "undefined") {
    const active =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const all = focusableElements();
    const index = active ? all.indexOf(active) : -1;
    opener.current = active;
    before.current = index >= 0 ? all.slice(0, index) : [];
    after.current = index >= 0 ? all.slice(index + 1) : all;
  }
  wasOpen.current = open;
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content
          className="dialog"
          onCloseAutoFocus={(event) => {
            const candidates = [
              opener.current,
              ...[...before.current].reverse(),
              ...after.current,
              ...focusableElements(),
            ];
            opener.current = null;
            before.current = [];
            after.current = [];
            for (const target of candidates) {
              if (!canRestoreFocus(target)) continue;
              event.preventDefault();
              target.focus();
              if (document.activeElement === target) return;
            }
          }}
        >
          <div className="dialog-heading">
            <Dialog.Title>{title}</Dialog.Title>
            <Dialog.Close asChild>
              <button className="icon-button" aria-label={t("common.close")}>
                <CloseIcon />
              </button>
            </Dialog.Close>
          </div>
          <Dialog.Description className={description ? "muted" : "sr-only"}>
            {description ?? title}
          </Dialog.Description>
          {children}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
export function Confirm({
  title,
  description,
  onConfirm,
  children,
  danger = true,
}: {
  title: string;
  description: string;
  onConfirm: () => Promise<unknown>;
  children: ReactNode;
  danger?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const { t } = useI18n();
  return (
    <>
      <span onClick={() => setOpen(true)}>{children}</span>
      <Modal
        title={title}
        description={description}
        open={open}
        onOpenChange={(v) => {
          if (!busy) setOpen(v);
        }}
      >
        <div className="dialog-actions">
          <button onClick={() => setOpen(false)} disabled={busy}>
            {t("common.cancel")}
          </button>
          <button
            className={danger ? "danger" : "primary"}
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              try {
                await onConfirm();
                setOpen(false);
              } catch (e) {
                toast.error(errorText(e, t));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? t("common.working") : t("common.confirm")}
          </button>
        </div>
      </Modal>
    </>
  );
}
export function Actions({
  label,
  items,
  disabled = false,
}: {
  label: string;
  items: { label: string; action: () => void; danger?: boolean }[];
  disabled?: boolean;
}) {
  return (
    <Menu.Root>
      <Menu.Trigger asChild>
        <button
          className="icon-button"
          aria-label={label}
          title={label}
          disabled={disabled}
        >
          <MoreHorizontalIcon />
        </button>
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Content className="menu" align="end">
          {items.map((item) => (
            <Menu.Item
              key={item.label}
              className={item.danger ? "text-danger" : ""}
              onSelect={item.action}
            >
              {item.label}
            </Menu.Item>
          ))}
        </Menu.Content>
      </Menu.Portal>
    </Menu.Root>
  );
}
export function Empty({
  title,
  detail,
  children,
  role,
  className,
}: {
  title: string;
  detail?: string;
  children?: ReactNode;
  role?: string;
  className?: string;
}) {
  return (
    <div className={`empty${className ? ` ${className}` : ""}`} role={role}>
      <strong>{title}</strong>
      {detail && <p className="muted">{detail}</p>}
      {children}
    </div>
  );
}
export function Loading() {
  const { t } = useI18n();
  return (
    <div className="loading" role="status">
      <span className="skeleton" />
      <span className="skeleton" />
      <span>{t("common.loading")}</span>
    </div>
  );
}
export const ERROR_CODE_KEYS: Record<string, string> = {
  unauthorized: "error.code.unauthorized",
  authentication_throttled: "error.code.authentication_throttled",
  insufficient_scope: "error.code.insufficient_scope",
  csrf_rejected: "error.code.csrf_rejected",
  not_found: "error.code.not_found",
  notebook_identity_mismatch: "error.code.notebook_identity_mismatch",
  notebook_not_found: "error.code.notebook_not_found",
  validation_error: "error.code.validation_error",
  invalid_request: "error.code.invalid_request",
  invalid_value: "error.code.invalid_value",
  upload_too_large: "error.code.upload_too_large",
  upload_error: "error.code.upload_error",
  upload_timeout: "error.code.upload_timeout",
  network_error: "error.code.network_error",
  http_error: "error.code.http_error",
  database_error: "error.code.database_error",
  internal_error: "error.code.internal_error",
  operation_failed: "error.code.operation_failed",
  database_unreachable: "error.code.database_unreachable",
  database_uninitialized: "error.code.database_uninitialized",
  database_needs_migration: "error.code.database_needs_migration",
  source_not_editable: "error.code.source_not_editable",
  source_managed: "error.code.source_managed",
  source_raw_missing: "error.code.source_raw_missing",
  source_raw_released: "error.code.source_raw_released",
  note_deleted: "error.code.note_deleted",
  version_conflict: "error.code.version_conflict",
  thread_busy: "error.code.thread_busy",
  cloud_unavailable: "error.code.cloud_unavailable",
  cloud_sdk_missing: "error.code.cloud_sdk_missing",
  cloud_config_invalid: "error.code.cloud_config_invalid",
  cloud_busy: "error.code.cloud_busy",
  cloud_query_failed: "error.code.cloud_query_failed",
  cloud_start_failed: "error.code.cloud_start_failed",
  cloud_start_timeout: "error.code.cloud_start_timeout",
  interrupted: "error.code.interrupted",
  model_unavailable: "error.code.model_unavailable",
  cli_error: "error.code.cli_error",
  cli_empty: "error.code.cli_empty",
  cli_malformed: "error.code.cli_malformed",
  cli_protocol_error: "error.code.cli_protocol_error",
  model_timeout: "error.code.model_timeout",
  model_overloaded: "error.code.model_overloaded",
  model_rate_limited: "error.code.model_rate_limited",
  model_connection_error: "error.code.model_connection_error",
  model_stream_error: "error.code.model_stream_error",
  model_input_too_large: "error.code.model_input_too_large",
  model_output_limit: "error.code.model_output_limit",
  model_refusal: "error.code.model_refusal",
  model_incomplete: "error.code.model_incomplete",
  answer_failed: "error.code.answer_failed",
  answer_incomplete: "error.code.answer_incomplete",
  artifact_not_ready: "error.code.artifact_not_ready",
  audio_unavailable: "error.code.audio_unavailable",
  model_api_error: "error.code.model_api_error",
  fake_error: "error.code.fake_error",
  context_too_large: "error.code.context_too_large",
  page_failed: "error.code.page_failed",
  not_page: "error.code.not_page",
  renderer_version: "error.code.renderer_version",
  page_unavailable: "error.code.page_unavailable",
  page_invalid: "error.code.page_invalid",
  page_block_unknown: "error.code.page_block_unknown",
  page_png_unavailable: "error.code.page_png_unavailable",
  confirmation_required: "error.code.confirmation_required",
  reprocess_all_required: "error.code.reprocess_all_required",
  invalid_range: "error.code.invalid_range",
  invalid_new_token: "error.code.invalid_new_token",
  inbox_not_new: "error.code.inbox_not_new",
  inbox_accepted: "error.code.inbox_accepted",
  archive_damaged: "error.code.archive_damaged",
  archive_error: "error.code.archive_error",
  archive_newer: "error.code.archive_newer",
  archive_not_encrypted: "error.code.archive_not_encrypted",
  archive_passphrase_required: "error.code.archive_passphrase_required",
  archive_too_large: "error.code.archive_too_large",
  archive_truncated: "error.code.archive_truncated",
  archive_unsupported: "error.code.archive_unsupported",
  archive_wrong_passphrase: "error.code.archive_wrong_passphrase",
  channel_body_too_large: "error.code.channel_body_too_large",
  channel_not_found: "error.code.channel_not_found",
  channel_notebooks_unavailable: "error.code.channel_notebooks_unavailable",
  channel_unauthorized: "error.code.channel_unauthorized",
  confirmation_mismatch: "error.code.confirmation_mismatch",
  invalid_channel_event: "error.code.invalid_channel_event",
  notebook_not_empty: "error.code.notebook_not_empty",
  notebook_not_prepared: "error.code.notebook_not_prepared",
  passphrase_too_short: "error.code.passphrase_too_short",
  plain_credentials_refused: "error.code.plain_credentials_refused",
  restore_failed: "error.code.restore_failed",
  restore_incomplete: "error.code.restore_incomplete",
  restore_running: "error.code.restore_running",
  migration_running: "error.code.migration_running",
  schema_mismatch: "error.code.schema_mismatch",
  snapshot_too_old: "error.code.snapshot_too_old",
  unsupported_column: "error.code.unsupported_column",
  cancelled: "error.code.cancelled",
  input_too_large: "error.code.input_too_large",
  invalid_publish_request: "error.code.invalid_publish_request",
  publish_pending_limit: "error.code.publish_pending_limit",
  publish_release_conflict: "error.code.publish_release_conflict",
  publish_storage_limit: "error.code.publish_storage_limit",
  publish_timeout: "error.code.publish_timeout",
  publish_unavailable: "error.code.publish_unavailable",
  publish_version_conflict: "error.code.publish_version_conflict",
  verification_failed: "error.code.verification_failed",
  grant_conflict: "error.code.grant_conflict",
  notebook_unavailable: "error.code.notebook_unavailable",
  notebook_configuration_unavailable: "error.code.notebook_configuration_unavailable",
  search_failed: "error.code.search_failed",
  search_timeout: "error.code.search_timeout",
  token_inactive: "error.code.token_inactive",
  token_not_found: "error.code.token_not_found",
  source_not_found: "error.code.source_not_found",
  source_not_derived: "error.code.source_not_derived",
  version_not_current: "error.code.version_not_current",
  publish_approval_invalid: "error.code.publish_approval_invalid",
  publish_attestation_forbidden: "error.code.publish_attestation_forbidden",
};
const RETRYABLE_CODES = new Set([
  "network_error",
  "upload_timeout",
  "model_timeout",
  "cloud_start_timeout",
  "cloud_busy",
  "model_overloaded",
  "model_rate_limited",
  "snapshot_too_old",
  "restore_failed",
  "archive_error",
  "channel_notebooks_unavailable",
]);
export function isNetworkFailure(e: unknown): boolean {
  if (e instanceof APIError && e.code === "network_error") return true;
  if (
    e instanceof Error &&
    (e.name === "TypeError" ||
      e.name === "AbortError" ||
      e.name === "TimeoutError")
  ) {
    return true;
  }
  return false;
}
export function canRetryError(error: unknown): boolean {
  if (error instanceof APIError) {
    if (RETRYABLE_CODES.has(error.code)) return true;
    return (
      error.status === 0 ||
      error.status === 408 ||
      error.status === 429 ||
      error.status >= 500
    );
  }
  return true;
}
export function translateErrorCode(
  code: string | null | undefined,
  t: (key: string) => string,
): string | null {
  if (!code) return null;
  const key = ERROR_CODE_KEYS[code] ?? `error.code.${code}`;
  const translated = t(key);
  return translated && translated !== key ? translated : null;
}
export type AnswerWarningItem =
  | string
  | {
      code: string;
      detail: string;
      marker?: number | null;
    };
function translateWarningItem(
  w: AnswerWarningItem,
  t: (k: string, v?: Record<string, string | number>) => string,
): string {
  if (typeof w === "string") return w;
  if (w.code === "output_truncated") return t("chat.warnTruncated");
  if (w.code === "invalid_citation")
    return t("chat.warnInvalidCitation", { number: w.marker ?? "" });
  if (w.code === "invalid_metadata") return t("chat.warnInvalidMetadata");
  if (w.code === "renderer_unavailable")
    return t("chat.warnRendererUnavailable");
  if (w.code === "page_render_failed") return t("chat.warnPageRenderFailed");
  const key = `chat.warn.${w.code}`;
  const translated = t(key);
  return translated !== key ? translated : w.detail || w.code;
}
export function formatAnswerWarnings(
  message: {
    warnings?: AnswerWarningItem[];
    warning_details?: AnswerWarningItem[];
  },
  t: (k: string, v?: Record<string, string | number>) => string,
): string[] {
  const details = message.warning_details ?? [];
  const warnings = message.warnings ?? [];
  // Structured details describe the warnings appended by current producers.
  // Keep any older leading strings too, without trying to classify their prose.
  const items = [
    ...warnings.slice(0, Math.max(0, warnings.length - details.length)),
    ...details,
  ];
  return items.map((w) => translateWarningItem(w, t));
}
export function formatAnswerGap(
  message: {
    gap?: string | null;
    gap_code?: string | null;
  },
  t: (k: string) => string,
): string | null {
  if (!message.gap) return null;
  if (message.gap_code === "insufficient_evidence") {
    return t("chat.gapDefault");
  }
  return message.gap;
}
export function ErrorState({
  error,
  retry,
  onRetry,
}: {
  error: unknown;
  retry?: () => void;
  onRetry?: () => void;
}) {
  const { t } = useI18n();
  const retryAction = retry ?? onRetry;
  const primary = errorText(error, t);
  const detail =
    error instanceof APIError &&
    translateErrorCode(error.code, t) &&
    error.message &&
    error.message !== primary &&
    ![
      "unauthorized",
      "insufficient_scope",
      "not_found",
      "notebook_not_found",
      "csrf_rejected",
      "network_error",
    ].includes(error.code)
      ? error.message
      : null;
  return (
    <div className="error-state" role="alert">
      <strong>{t("common.error")}</strong>
      <p>{primary}</p>
      {detail && <p className="caption muted">{detail}</p>}
      {retryAction && canRetryError(error) && (
        <button onClick={retryAction}>{t("common.retry")}</button>
      )}
    </div>
  );
}
const bareCode = /^[a-z][a-z0-9]*(_[a-z0-9]+)+$/;
function bareCodeText(code: string, t: (key: string) => string): string {
  const mapped = translateErrorCode(code, t);
  if (mapped) return mapped;
  const key = `error.code.${code}`;
  const text = t(key);
  return text !== key ? text : t("error.unknown");
}
export const errorText = (e: unknown, t?: (key: string) => string): string => {
  if (typeof e === "string") return e;
  if (e instanceof APIError && t) {
    return translateErrorCode(e.code, t) ?? t("error.unknown");
  }
  if (isNetworkFailure(e) && t) {
    return t("error.code.network_error");
  }
  if (e instanceof Error) {
    if (t && bareCode.test(e.message)) return bareCodeText(e.message, t);
    return e.message;
  }
  return t ? t("error.unknown") : String(e);
};
class ErrorBoundaryCore extends Component<
  {
    children: ReactNode;
    resetKey?: unknown;
    fallback: (reset: () => void, error: unknown) => ReactNode;
  },
  { error: unknown }
> {
  state: { error: unknown } = { error: null };
  static getDerivedStateFromError(error: unknown) {
    return { error };
  }
  componentDidUpdate(prevProps: { resetKey?: unknown }) {
    if (
      this.state.error !== null &&
      prevProps.resetKey !== this.props.resetKey
    ) {
      this.setState({ error: null });
    }
  }
  componentDidCatch(_error: unknown, _info: ErrorInfo) {}
  render() {
    if (this.state.error !== null) {
      return this.props.fallback(
        () => this.setState({ error: null }),
        this.state.error,
      );
    }
    return this.props.children;
  }
}
export function ErrorBoundary({
  children,
  level = "panel",
  resetKey,
  queryKeys,
  onClose,
  closeLabel,
}: {
  children: ReactNode;
  level?: "panel" | "root";
  resetKey?: unknown;
  queryKeys?: ReadonlyArray<readonly unknown[]>;
  onClose?: () => void;
  closeLabel?: string;
}) {
  const { t } = useI18n();
  let queryClient: ReturnType<typeof useQueryClient> | null = null;
  try {
    // eslint-disable-next-line react-hooks/rules-of-hooks
    queryClient = useQueryClient();
  } catch {
    queryClient = null;
  }
  return (
    <ErrorBoundaryCore
      resetKey={resetKey}
      fallback={(reset) => {
        const reload = () => {
          if (queryKeys?.length) {
            for (const key of queryKeys) {
              queryClient?.removeQueries({ queryKey: key });
            }
          } else {
            queryClient?.removeQueries({
              predicate: (q) =>
                q.queryKey[0] !== "session" && q.queryKey[0] !== "notebook",
            });
          }
          reset();
        };
        return level === "root" ? (
          <div className="page">
            <Empty
              role="alert"
              className="error-state"
              title={t("error.pageTitle")}
              detail={t("error.pageDetail")}
            >
              <div className="row">
                <button onClick={reload}>{t("common.retry")}</button>
                <a className="button primary" href="/">
                  {t("auth.returnToNotebooks")}
                </a>
              </div>
            </Empty>
          </div>
        ) : (
          <Empty
            role="alert"
            className="error-state"
            title={t("error.panelTitle")}
            detail={t("error.panelDetail")}
          >
            <div className="row">
              <button onClick={reload}>{t("error.reloadPanel")}</button>
              {onClose && (
                <button
                  className="secondary"
                  onClick={() => {
                    reset();
                    onClose();
                  }}
                >
                  {closeLabel ?? t("common.close")}
                </button>
              )}
            </div>
          </Empty>
        );
      }}
    >
      {children}
    </ErrorBoundaryCore>
  );
}
export function RouteError({ reset }: { error?: unknown; reset?: () => void }) {
  const { t } = useI18n();
  return (
    <div className="page">
      <Empty
        role="alert"
        className="error-state"
        title={t("error.pageTitle")}
        detail={t("error.pageDetail")}
      >
        <div className="row">
          {reset && <button onClick={reset}>{t("common.retry")}</button>}
          <a className="button primary" href="/">
            {t("auth.returnToNotebooks")}
          </a>
        </div>
      </Empty>
    </div>
  );
}
export function Status({ state }: { state: string }) {
  const { t, language } = useI18n();
  const normalized = state.toLowerCase();
  const key = `state.${normalized}`;
  const translated = t(key);
  const label =
    translated !== key
      ? translated
      : language === "en"
        ? normalized.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase())
        : t("state.unknown");
  return <StatusChip state={normalized}>{label}</StatusChip>;
}
export function StatusChip({
  state,
  children,
}: {
  state: string;
  children: ReactNode;
}) {
  const normalized =
    (
      {
        ok: "ready",
        failure: "failed",
        warning: "needs_migration",
        completed: "succeeded",
        accepted: "ready",
        answered: "ready",
      } as Record<string, string>
    )[state] ?? state;
  const Icon = ["ready", "succeeded", "available"].includes(normalized)
    ? DoneIcon
    : ["failed", "unreachable", "terminated", "needs_migration"].includes(
          normalized,
        )
      ? WarningIcon
      : [
            "processing",
            "running",
            "pending",
            "queued",
            "starting",
            "stopping",
            "provisioning",
          ].includes(normalized)
        ? LoadingIcon
        : InfoIcon;
  return (
    <span className={`status status-${normalized}`}>
      <Icon aria-hidden="true" />
      {children}
    </span>
  );
}
export function Evidence({ state }: { state: string }) {
  const { t } = useI18n();
  const Icon = state === "partial" ? WarningIcon : InfoIcon;
  return (
    <span
      className={`evidence evidence-${state}`}
      title={state === "grounded" ? t("chat.citationBadgeHint") : undefined}
    >
      <Icon aria-hidden="true" />
      {t(`chat.${state}`)}
    </span>
  );
}
export function Derived() {
  const { t } = useI18n();
  return <span className="status derived">{t("common.derived")}</span>;
}
export function Switch({
  checked,
  onChange,
  label,
  disabled = false,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      role="switch"
      aria-label={label}
      aria-checked={checked}
      disabled={disabled}
      className="switch"
      onClick={() => onChange(!checked)}
    >
      <span />
    </button>
  );
}
export function bytes(value: number, language = "en") {
  return new Intl.NumberFormat(language, {
    style: "unit",
    unit:
      value >= 2 ** 30
        ? "gigabyte"
        : value >= 2 ** 20
          ? "megabyte"
          : "kilobyte",
    maximumFractionDigits: 1,
  }).format(
    value / (value >= 2 ** 30 ? 2 ** 30 : value >= 2 ** 20 ? 2 ** 20 : 1024),
  );
}
export function safeURL(value: string | null | undefined) {
  if (!value) return undefined;
  try {
    const u = new URL(value);
    return ["https:", "http:"].includes(u.protocol) ? u.href : undefined;
  } catch {
    return undefined;
  }
}
