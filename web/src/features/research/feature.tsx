import type { Feature } from "../../app/features";
import { lazyView } from "../../components/lazyView";

export default {
  id: "research",
  routes: [
    { path: "/research", component: lazyView(() => import("./Research")) },
  ],
} satisfies Feature;
