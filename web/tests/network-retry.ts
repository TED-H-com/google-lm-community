import type { Page, Request } from "@playwright/test";

const networkChanged = "net::ERR_NETWORK_CHANGED";

export function isNetworkChanged(error: unknown): boolean {
  return (
    error instanceof Error &&
    /(?:^|\s)net::ERR_NETWORK_CHANGED(?=\s|$)/.test(error.message)
  );
}

/** Retry this one operation once; a second failure and every other error propagate. */
export async function retryNetworkChanged<T>(
  operation: () => Promise<T>,
  onRetry: () => void,
): Promise<T> {
  try {
    return await operation();
  } catch (error) {
    if (!isNetworkChanged(error)) throw error;
    onRetry();
    return operation();
  }
}

/** A module GET can fail while goto itself returns 200. Include those load failures. */
export function retryNavigation<T>(
  page: Pick<Page, "on" | "off">,
  navigate: () => Promise<T>,
  onRetry: () => void,
): Promise<T> {
  return retryNetworkChanged(async () => {
    const failures: string[] = [];
    const failed = (request: Request) => {
      failures.push(request.failure()?.errorText ?? "unknown request failure");
    };
    page.on("requestfailed", failed);
    try {
      let response: T;
      try {
        response = await navigate();
      } catch (error) {
        if (
          isNetworkChanged(error) &&
          failures.some((failure) => failure !== networkChanged)
        ) {
          throw new AggregateError(
            [error, ...failures.map((failure) => new Error(failure))],
            "Navigation requests failed for multiple reasons",
          );
        }
        throw error;
      }
      if (
        failures.length &&
        failures.every((error) => error === networkChanged)
      ) {
        throw new Error(networkChanged);
      }
      if (failures.includes(networkChanged)) {
        throw new AggregateError(
          failures.map((error) => new Error(error)),
          "Navigation requests failed for multiple reasons",
        );
      }
      return response;
    } finally {
      page.off("requestfailed", failed);
    }
  }, onRetry);
}
