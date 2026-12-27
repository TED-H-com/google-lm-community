import {
  createRootRoute,
  createRouter,
  useParams,
} from "@tanstack/react-router";
import { routes } from "./features";
import { createFeatureRoutes } from "./route-paths.generated";
import { Shell } from "../features/shell/Shell";
import { useI18n } from "./i18n";
import { Empty, ErrorBoundary, RouteError } from "../components/ui";
function NotFound() {
  const { t } = useI18n();
  return (
    <Empty title={t("common.empty")}>
      <a href="/">{t("app.notebooks")}</a>
    </Empty>
  );
}
const root = createRootRoute({
  component: Shell,
  notFoundComponent: NotFound,
  errorComponent: ({ error, reset }) => (
    <RouteError error={error} reset={reset} />
  ),
});
const children = createFeatureRoutes(root, (path) => {
  const Page = routes.find((route) => route.path === path)!.component;
  return function FeatureRoute() {
    const { nb } = useParams({ strict: false }) as { nb?: string };
    return (
      <ErrorBoundary level="root">
        <Page key={nb ?? "root"} nb={nb ?? ""} />
      </ErrorBoundary>
    );
  };
});
export const router = createRouter({
  routeTree: root.addChildren(children),
  defaultPreload: "intent",
  defaultErrorComponent: ({ error, reset }) => (
    <RouteError error={error} reset={reset} />
  ),
});
declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
