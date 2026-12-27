import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Pages = lazyView(() => import("./Pages").then(m => ({ default: m.Pages })));
const PageMessage = lazyView(() => import("./PageMessage").then(m => ({ default: m.PageMessage })));
export default {
  id: "pages",
  routes: [{ path: "/n/$nb/pages", component: Pages }],
  navigation: [{ label: "pages.title", path: "/n/$nb/pages", notebook: true }],
  messageRenderers: [{ format: "page", component: PageMessage }],
} satisfies Feature;
