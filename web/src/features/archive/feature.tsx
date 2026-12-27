import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Archive = lazyView(() => import("./Archive").then(m => ({ default: m.Archive })));
export default {
  id: "archive",
  settings: [{ id: "archive", component: Archive }],
} satisfies Feature;
