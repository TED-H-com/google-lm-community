import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Connect = lazyView(() => import("./Connect").then(m => ({ default: m.Connect })));
export default {
  id: "connect",
  settings: [{ id: "connect", component: Connect }],
} satisfies Feature;
