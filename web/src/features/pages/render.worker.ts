import {
  render,
  stablePrefix,
  type RenderInput,
} from "../../../packages/page-renderer/index.js";
import tokensCss from "../../styles/tokens.css?raw";
self.onmessage = (
  event: MessageEvent<RenderInput & { streaming?: boolean }>,
) => {
  const input = {
    ...event.data,
    options: { tokensCss, ...event.data.options },
  };
  if (input.streaming) input.draft = stablePrefix(input.draft);
  // Incomplete last panels are omitted until they form a valid stable prefix.
  let result = render(input);
  while (input.streaming && !result.ok && input.draft.includes("\n## ")) {
    input.draft = input.draft.slice(0, input.draft.lastIndexOf("\n## "));
    result = render(input);
  }
  self.postMessage(result);
};
