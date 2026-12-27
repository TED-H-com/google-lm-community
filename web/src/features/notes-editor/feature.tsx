import { lazy, Suspense } from "react";
import type { Feature, PageProps, PanelProps } from "../../app/features";
import { Loading } from "../../components/ui";
const Notes = lazy(() =>
  import("./Notes").then((module) => ({ default: module.Notes })),
);
const QuoteSource = lazy(() =>
  import("./QuoteSource").then((module) => ({ default: module.QuoteSource })),
);
const Page = (props: PageProps) => (
  <Suspense fallback={<Loading />}>
    <Notes {...props} />
  </Suspense>
);
const Panel = (props: PanelProps) => (
  <Suspense fallback={<Loading />}>
    <Notes {...props} compact />
  </Suspense>
);
export default {
  id: "notes-editor",
  // A passage link in a note is previewed inside the editor (Passage.tsx); its address,
  // /n/{notebook}/passage, belongs to the workspace, which opens the source viewer on it.
  routes: [{ path: "/n/$nb/notes", component: Page }],
  navigation: [{ path: "/n/$nb/notes", label: "editor.title", notebook: true }],
  rightPanels: [{ id: "notes", label: "editor.title", component: Panel }],
  // A note is a source: an answer saved as a note, an upload or a deletion changes this list.
  sourceCaches: ["editor-notes"],
  sourceViewers: [
    {
      id: "note-quotes",
      matches: () => true,
      component: (props) => (
        <Suspense fallback={<Loading />}>
          <QuoteSource {...props} />
        </Suspense>
      ),
    },
  ],
} satisfies Feature;
