import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Workspace = lazyView(
  () => import("./Workspace").then(m => ({ default: m.Workspace })),
  // A direct notebook visit needs this screen; fetch alongside session/bootstrap work.
  /^\/n\/[^/]+\/?$/.test(window.location.pathname),
);
const PassageLink = lazyView(() => import("./PassageLink").then(m => ({ default: m.PassageLink })));
export default {
  id: "workspace",
  routes: [
    { path: "/n/$nb", component: Workspace },
    // The one address of a cited passage; see PassageLink.
    { path: "/n/$nb/passage", component: PassageLink },
  ],
  navigation: [
    { label: "workspace.chat", path: "/n/$nb", notebook: true, order: 0 },
  ],
} satisfies Feature;
