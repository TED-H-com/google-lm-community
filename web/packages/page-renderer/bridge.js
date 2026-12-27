// Fixed byte-for-byte script. No author content or per-frame IDs enter executable text.
(() => {
  const origin = document.documentElement.dataset.parentOrigin;
  if (!origin || parent === window) return;
  const send = (data) =>
    parent.postMessage(
      {
        pageBridge: 1,
        renderId: document.documentElement.dataset.renderId,
        ...data,
      },
      origin,
    );
  let lastHeight = 0;
  const size = () => {
    const height = Math.ceil(document.body.getBoundingClientRect().height);
    if (height !== lastHeight) {
      lastHeight = height;
      send({ type: "height", height });
    }
  };
  new ResizeObserver(size).observe(document.body);
  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const link = target?.closest("a");
    if (link) {
      event.preventDefault();
      if (link.dataset.cite) send({ type: "cite", alias: link.dataset.cite });
      else send({ type: "link", href: link.getAttribute("href") });
    }
    const button = target?.closest("button[data-feedback]");
    if (button) {
      const block = button.closest("[data-block]");
      if (block)
        send({
          type: "feedback",
          key: block.dataset.block,
          kind: button.dataset.feedback,
        });
    }
  });
  size();
})();
