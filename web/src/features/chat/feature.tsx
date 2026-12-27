import type { Feature } from "../../app/features";
import { lazyView } from "../../components/lazyView";
const Markdown = lazyView(() => import("../../components/Markdown").then(m => ({ default: m.Markdown })));
export default {
  id: "chat",
  messageRenderers: [
    {
      format: "markdown",
      component: ({ message, onCitation, sources }) => (
        <Markdown
          text={message.content}
          citations={
            message.role === "assistant" ? message.citations : undefined
          }
          markers={
            message.role === "assistant" && message.status !== "streaming"
              ? (message.markers ?? [])
              : undefined
          }
          streaming={
            message.role === "assistant" && message.status === "streaming"
          }
          sources={sources}
          onCitation={onCitation}
        />
      ),
    },
  ],
} satisfies Feature;
