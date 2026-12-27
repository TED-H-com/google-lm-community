import { lazyView } from "../../components/lazyView";
import type { Feature } from "../../app/features";
const Studio = lazyView(() => import("./Studio").then(m => ({ default: m.Studio })));
const StudioPage = lazyView(() => import("./Studio").then(m => ({ default: m.StudioPage })));
export default {
  id: "studio",
  routes: [{ path: "/n/$nb/studio", component: StudioPage }],
  navigation: [
    { path: "/n/$nb/studio", label: "studio.title", notebook: true },
  ],
  rightPanels: [{ id: "studio", label: "studio.title", component: (props) => <Studio {...props} panel /> }],
  sourceCaches: ["studio-sources"],
} satisfies Feature;
