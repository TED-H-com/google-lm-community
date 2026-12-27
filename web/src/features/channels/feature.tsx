import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Channels = lazyView(() => import("./Channels").then(m => ({ default: m.Channels })));
export default {
  id: "channels",
  settings: [
    {
      id: "channels",
      component: Channels,
    },
  ],
} satisfies Feature;
