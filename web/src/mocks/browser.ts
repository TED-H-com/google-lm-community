import { setupWorker } from "msw/browser";
import { handlers } from "./handlers";
export async function startMocks(mode: string, timeoutMs = 2500) {
  const worker = setupWorker(...handlers(mode));
  const tryStart = () =>
    new Promise<void>((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error("Mock worker activation timed out")),
        timeoutMs,
      );
      worker
        .start({
          onUnhandledRequest: "bypass",
          quiet: true,
        })
        .then(
          () => {
            clearTimeout(timer);
            resolve();
          },
          (err) => {
            clearTimeout(timer);
            reject(err);
          },
        );
    });
  try {
    await tryStart();
  } catch {
    await tryStart();
  }
}
