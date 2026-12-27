import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Activity = lazyView(() => import("./Activity").then(m => ({ default: m.Activity })));
export default {
  id: "activity",
  routes: [{ path: "/n/$nb/activity", component: Activity }],
  navigation: [
    {
      label: "workspace.activity",
      path: "/n/$nb/activity",
      notebook: true,
      order: 20,
    },
  ],
} satisfies Feature;
