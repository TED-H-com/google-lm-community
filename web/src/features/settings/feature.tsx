import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Settings = lazyView(() => import("./Settings").then(m => ({ default: m.Settings })));
export default {
  id: "settings",
  routes: [{ path: "/n/$nb/settings", component: Settings }],
  navigation: [
    {
      label: "workspace.settings",
      path: "/n/$nb/settings",
      notebook: true,
      order: 30,
    },
  ],
} satisfies Feature;
