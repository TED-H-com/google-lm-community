type UnauthorizedHandler = () => Promise<boolean | void> | boolean | void;
let unauthorizedHandler: UnauthorizedHandler | null = null;
let unauthorizedCheckInFlight: Promise<boolean> | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): () => void {
  unauthorizedHandler = handler;
  return () => { if (unauthorizedHandler === handler) unauthorizedHandler = null; };
}

export function notifyUnauthorized(): Promise<boolean> {
  if (unauthorizedCheckInFlight) return unauthorizedCheckInFlight;
  if (!unauthorizedHandler) return Promise.resolve(false);
  const handler = unauthorizedHandler;
  unauthorizedCheckInFlight = Promise.resolve().then(handler)
    .then((authenticated) => authenticated === true, () => false)
    .finally(() => { unauthorizedCheckInFlight = null; });
  return unauthorizedCheckInFlight;
}

export class APIError extends Error {
  constructor(
    public status: number,
    public code: string,
    detail: string,
    public problemType?: string,
  ) { super(detail); }
}

/** The one decision point shared by fetch, streaming responses and XHR uploads. */
export async function responseError(
  status: number,
  code: string,
  detail: string,
  checkSession = true,
  problemType?: string,
): Promise<APIError> {
  if (status === 401 && checkSession && await notifyUnauthorized()) {
    // Some extension routes require owner credentials and may still answer 401.
    // An authenticated browser session has been refused permission, not expired.
    return new APIError(403, "insufficient_scope", "");
  }
  return new APIError(status, code, detail, problemType);
}
export const apiBase = import.meta.env.VITE_API_BASE ?? "/api/v1";
export function endpoint(path: string) {
  return `${apiBase}${path}`;
}
export const nbPath = (nb: string) => `/notebooks/${encodeURIComponent(nb)}`;
export async function checked(response: Response, checkSession = true): Promise<Response> {
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw await responseError(
      response.status,
      problem.code ?? "http_error",
      problem.detail ?? response.statusText,
      checkSession,
      problem.type,
    );
  }
  return response;
}
export async function request<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("X-GLM-Request", "1");
  if (init.body && !(init.body instanceof FormData))
    headers.set("Content-Type", "application/json");
  const response = await checked(
    await fetch(endpoint(path), {
      ...init,
      headers,
      credentials: "same-origin",
    }),
    path.split("?")[0] !== "/session",
  );
  return response.status === 204 ? (undefined as T) : response.json();
}
export const json = (value: unknown, method = "POST"): RequestInit => ({
  method,
  body: JSON.stringify(value),
});
export async function allPages<T>(
  path: string,
  signal?: AbortSignal,
): Promise<T[]> {
  const items: T[] = [];
  let cursor: string | null = null;
  do {
    const page: { items: T[]; next_cursor: string | null } = await request(
      `${path}${path.includes("?") ? "&" : "?"}limit=200${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      { signal },
    );
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}
export function upload<T>(
  path: string,
  file: File,
  progress: (sent: number, total: number) => void,
): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", endpoint(path));
    xhr.setRequestHeader("X-GLM-Request", "1");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) progress(e.loaded, e.total);
    };
    xhr.upload.onload = () => progress(file.size, file.size);
    xhr.onload = async () => {
      let body;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        reject(await responseError(xhr.status, "upload_error", xhr.statusText));
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(await responseError(xhr.status, body.code ?? "http_error", body.detail ?? xhr.statusText));
    };
    xhr.onerror = () =>
      reject(new APIError(0, "network_error", "Network connection lost"));
    xhr.timeout = 600000;
    xhr.ontimeout = () =>
      reject(new APIError(0, "upload_timeout", "Upload timed out"));
    const form = new FormData();
    form.append("file", file);
    xhr.send(form);
  });
}
