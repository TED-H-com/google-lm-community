import type { Feature } from "../../app/features";
import { lazyView } from "../../components/lazyView";

const Notebooks = lazyView(() =>
  import("./Notebooks").then((m) => ({ default: m.Notebooks })),
);
const CloudFleet = lazyView(() =>
  import("./Notebooks").then((m) => ({ default: m.CloudFleet })),
);

export default {
  id: "notebooks",
  routes: [
    { path: "/", component: Notebooks },
    { path: "/cloud", component: CloudFleet },
  ],
} satisfies Feature;
