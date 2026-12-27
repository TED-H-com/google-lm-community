import { StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "@tanstack/react-router";
import * as Tooltip from "@radix-ui/react-tooltip";
import { Notifications } from "./components/toasts";
import { Empty, ErrorBoundary } from "./components/ui";
import { router } from "./app/router";
import { I18nProvider, useI18n } from "./app/i18n";
import { ThemeProvider } from "./app/theme";
import { APIError } from "./api/client";
import "@toeverything/theme/style.css";
import "./styles/fonts.css";
import "katex/dist/katex.min.css";
import "./styles/tokens.css";
import "./styles/app.css";
import "./styles/touch.css";
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15000,
      retry: (count, error) =>
        count < 1 && (!(error instanceof APIError) || error.status >= 500),
      refetchOnWindowFocus: false,
    },
    mutations: { retry: false },
  },
});
let root: Root | null = null;
declare global {
  interface Window {
    __glmBooted?: () => void;
    __GLM_BOOT_TIMEOUT_MS__?: number;
  }
}
function getRoot() {
  if (!root) root = createRoot(document.getElementById("app")!);
  return root;
}
function StartupFallback({ onRetry }: { onRetry: () => void }) {
  const { t } = useI18n();
  return (
    <div className="page">
      <Empty title={t("error.startTitle")} detail={t("error.startDetail")}>
        <button className="primary" onClick={onRetry}>
          {t("common.retry")}
        </button>
      </Empty>
    </div>
  );
}
async function start() {
  try {
    if (import.meta.env.DEV) {
      const mode = import.meta.env.VITE_MOCK_API ?? "off";
      if (mode !== "off")
        await (await import("./mocks/browser")).startMocks(mode);
    }
    getRoot().render(
      <StrictMode>
        <ErrorBoundary level="root">
          <QueryClientProvider client={queryClient}>
            <I18nProvider>
              <ThemeProvider>
                <Tooltip.Provider delayDuration={350}>
                  <RouterProvider router={router} />
                  <Notifications />
                </Tooltip.Provider>
              </ThemeProvider>
            </I18nProvider>
          </QueryClientProvider>
        </ErrorBoundary>
      </StrictMode>,
    );
    window.__glmBooted?.();
  } catch {
    getRoot().render(
      <StrictMode>
        <I18nProvider>
          <ThemeProvider>
            <StartupFallback onRetry={() => void start()} />
          </ThemeProvider>
        </I18nProvider>
      </StrictMode>,
    );
    window.__glmBooted?.();
  }
}
void start();
