import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const System = lazyView(() => import("./System").then(m => ({ default: m.System })));

export default {
  id: "system",
  settings: [{ id: "system", component: System }],
} satisfies Feature;
