import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const OverviewPage = lazyView(() => import("./Learn").then(m => ({ default: m.OverviewPage })));
const LegacySourceRedirect = lazyView(() => import("./Learn").then(m => ({ default: m.LegacySourceRedirect })));
const InboxPage = lazyView(() => import("./Learn").then(m => ({ default: m.InboxPage })));
const GapsPage = lazyView(() => import("./Learn").then(m => ({ default: m.GapsPage })));
const WatchesPage = lazyView(() => import("./Learn").then(m => ({ default: m.WatchesPage })));
const QualityPage = lazyView(() => import("./Learn").then(m => ({ default: m.QualityPage })));
const OverviewPanel = lazyView(() => import("./Learn").then(m => ({ default: m.OverviewPanel })));
const SourceGuide = lazyView(() => import("./Learn").then(m => ({ default: m.SourceGuide })));
const LearningSettings = lazyView(() => import("./Settings").then(m => ({ default: m.LearningSettings })));
export default {
  id: "learn",
  routes: [
    { path: "/n/$nb/learn/source", component: LegacySourceRedirect },
    { path: "/n/$nb/learn", component: OverviewPage },
    { path: "/n/$nb/learn/inbox", component: InboxPage },
    { path: "/n/$nb/learn/gaps", component: GapsPage },
    { path: "/n/$nb/learn/watches", component: WatchesPage },
    { path: "/n/$nb/learn/quality", component: QualityPage },
  ],
  navigation: [{ path: "/n/$nb/learn", label: "learn.title", notebook: true }],
  settings: [{ id: "learn", component: LearningSettings }],
  rightPanels: [
    { id: "learn-overview", label: "learn.overview", component: OverviewPanel },
  ],
  sourceViewers: [
    {
      id: "learn-guide",
      matches: (source) => source.provenance === "original",
      component: SourceGuide,
    },
  ],
  sourceCaches: ["learn"],
} satisfies Feature;
