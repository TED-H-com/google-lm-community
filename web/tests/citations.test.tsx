import { render, screen, fireEvent, act } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { Markdown, CitationChip } from "../src/components/Markdown";
import { I18nProvider } from "../src/app/i18n";
import { citation, makeMessage } from "../src/mocks/data";
import chatFeature from "../src/features/chat/feature";
describe("citation renderer", () => {
  it("treats [n] as a citation only when a citation with marker n exists outside code", () => {
    const open = vi.fn();
    render(
      <I18nProvider>
        <Markdown
          text={
            'Evidence [1], unknown [8], invalid [0], year [2024]. Inline `[1]`. [link [1]](https://example.org).\n\n```js\nconst marker = "[1]";\n```'
          }
          citations={[citation]}
          onCitation={open}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(1);
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(document.body.textContent).toContain("[8]");
    expect(document.body.textContent).toContain("[0]");
    expect(document.body.textContent).toContain("[2024]");
    expect(document.querySelector("code")?.textContent).toBe("[1]");
    expect(document.querySelector("pre code")?.textContent).toContain(
      'const marker = "[1]";',
    );
  });
  it("keeps an escaped bracket and an indented code block from becoming citations", () => {
    const open = vi.fn();
    const view = render(
      <I18nProvider>
        <Markdown
          text={"Escaped \\[1] and \\[2024] then real [1]."}
          citations={[citation]}
          onCitation={open}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(1);
    expect(document.body.textContent).toContain("[2024]");
    view.rerender(
      <I18nProvider>
        <Markdown
          text={"    arr[1] is an index.\n\nReal fact [1]."}
          citations={[citation]}
          onCitation={open}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(1);
    expect(document.querySelector("pre code")?.textContent).toContain("arr[1]");
  });
  it("keeps entity-decoded and escaped brackets as text beside real citations", () => {
    render(
      <I18nProvider>
        <Markdown
          text={"&#91;2] then escaped \\[1] then real [1] and [2]."}
          citations={[citation, { ...citation, marker: 2 }]}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(
      1,
    );
    expect(screen.getAllByRole("button", { name: "Citation 2" })).toHaveLength(
      1,
    );
    expect(document.body.textContent).toContain(
      "[2] then escaped [1] then real",
    );
  });
  it("leaves markers in table cells and links as text", () => {
    render(
      <I18nProvider>
        <Markdown
          text={
            "| Text |\n| --- |\n| [link [1]](https://example.test) \\[1] then [1] |\n\nOutside [1]."
          }
          citations={[citation]}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(
      1,
    );
    expect(screen.getByRole("table")).toHaveTextContent(
      "link [1] [1] then [1]",
    );
  });
  it("keeps a whitespace-only line before a leading code block", () => {
    render(
      <I18nProvider>
        <Markdown
          text={"  \n    arr[1] is an index.\n\nReal fact [1]."}
          citations={[citation]}
        />
      </I18nProvider>,
    );
    expect(screen.getAllByRole("button", { name: "Citation 1" })).toHaveLength(
      1,
    );
    expect(document.querySelector("pre code")?.textContent).toContain("arr[1]");
  });
  it("preserves bracketed numbers in ordinary note Markdown", () => {
    render(
      <I18nProvider>
        <Markdown text="A note about item [1]." />
      </I18nProvider>,
    );
    expect(screen.getByText("A note about item [1].")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
  it("keeps uncited markers as literal text through the registered renderer and preserves user prose", async () => {
    const Renderer = chatFeature.messageRenderers[0].component;
    const message = {
      ...makeMessage("Evidence [8]"),
      status: "streaming" as const,
      citations: [],
    };
    const view = render(
      <I18nProvider>
        <Renderer message={message} onCitation={() => {}} sources={[]} />
      </I18nProvider>,
    );
    expect(await screen.findByText("Evidence [8]")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    view.rerender(
      <I18nProvider>
        <Renderer
          message={makeMessage("Question [8]", "user")}
          onCitation={() => {}}
          sources={[]}
        />
      </I18nProvider>,
    );
    expect(screen.getByText("Question [8]")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
  it("closes its preview on activation even when the viewer callback does not rerender chat", async () => {
    vi.useFakeTimers();
    const open = vi.fn();
    const view = render(
      <I18nProvider>
        <CitationChip citation={citation} onClick={open} />
      </I18nProvider>,
    );
    try {
      fireEvent.focus(screen.getByRole("button", { name: "Citation 1" }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200);
      });
      expect(document.querySelector(".citation-popover")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Citation 1" }));
      expect(open).toHaveBeenCalledWith(citation);
      expect(
        document.querySelector(".citation-popover"),
      ).not.toBeInTheDocument();
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });
  it("transforms cited markers outside code and leaves uncited, leading-zero, code, and link markers as text", () => {
    const open = vi.fn();
    render(
      <I18nProvider>
        <Markdown
          text={
            'Evidence [1], leading [01], unknown [8], invalid [0]. Inline `[1]`. [link [1]](https://example.org).\n\n```js\nconst marker = "[1]";\n```'
          }
          citations={[citation]}
          onCitation={open}
        />
      </I18nProvider>,
    );
    const chips = screen.getAllByRole("button", { name: "Citation 1" });
    expect(chips).toHaveLength(1);
    fireEvent.click(chips[0]);
    expect(open).toHaveBeenCalledWith(citation);
    expect(screen.getByRole("link")).toHaveTextContent("link [1]");
    expect(document.querySelector("pre")).toHaveTextContent(
      'const marker = "[1]";',
    );
    expect(document.body.textContent).toContain("[01]");
    expect(document.body.textContent).toContain("[8]");
    expect(document.body.textContent).toContain("[0]");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
  it.each(["en", "zh-Hant"])(
    "leaves uncited [n] as text during streaming and upgrades when cited (%s)",
    (language) => {
      localStorage.setItem("glm.language", language);
      const open = vi.fn();
      const view = render(
        <I18nProvider>
          <Markdown
            text="Evidence [8]"
            citations={[]}
            streaming
            onCitation={open}
          />
        </I18nProvider>,
      );
      expect(screen.getByText("Evidence [8]")).toBeInTheDocument();
      expect(screen.queryByRole("img")).not.toBeInTheDocument();
      expect(screen.queryByRole("button")).not.toBeInTheDocument();
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
      view.rerender(
        <I18nProvider>
          <Markdown text="Evidence [8]" citations={[]} onCitation={open} />
        </I18nProvider>,
      );
      expect(open).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain("Evidence [8]");
      expect(screen.queryByRole("img")).not.toBeInTheDocument();
      view.rerender(
        <I18nProvider>
          <Markdown
            text="Evidence [8]"
            citations={[{ ...citation, marker: 8 }]}
            onCitation={open}
          />
        </I18nProvider>,
      );
      expect(screen.queryByRole("img")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button"));
      expect(open).toHaveBeenCalledWith({ ...citation, marker: 8 });
      localStorage.setItem("glm.language", "en");
    },
  );
  it("keeps a link definition from swallowing a citation", () => {
    render(
      <I18nProvider>
        <Markdown
          text={"Alpha [1].\n\n[1]: https://example.com"}
          citations={[citation]}
        />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(1);
    expect(document.body.textContent).toContain("[1]: https://example.com");
    expect(
      [...document.querySelectorAll("a")].map((anchor) => anchor.textContent),
    ).not.toContain("1");
  });
  it("keeps a reference link from swallowing citations", () => {
    render(
      <I18nProvider>
        <Markdown
          text={"[link [1]][ref] and [1].\n\n[ref]: https://example.com"}
          citations={[citation]}
        />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(2);
    expect(document.body.textContent).toContain("[ref]: https://example.com");
  });
  it("parses emphasis around a citation the way it parses emphasis around [n]", () => {
    const text = "a*[1]*b and c**[1]**d";
    const plain = render(
      <I18nProvider>
        <Markdown text={text} />
      </I18nProvider>,
    );
    const plainHtml = document.querySelector(".markdown")?.innerHTML ?? "";
    plain.unmount();
    render(
      <I18nProvider>
        <Markdown text={text} citations={[citation]} />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(2);
    expect(document.querySelector("em button, strong button")).toBeNull();
    expect(document.querySelector("em")?.textContent).toBe("b and c");
    expect(document.querySelector("strong")).toBeNull();
    expect(plainHtml).toContain("<em>b and c</em>");
    expect(plainHtml).not.toContain("<strong>");
  });
  it("places a completed message only at the server's code-point spans", () => {
    const text = "😀[1] and also [1]";
    render(
      <I18nProvider>
        <Markdown
          text={text}
          citations={[citation]}
          markers={[{ marker: 1, start: 1, end: 4 }]}
        />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(1);
    expect(document.body.textContent).toContain("😀");
    expect(document.body.textContent).toContain("and also [1]");
  });
  it("leaves every bracket as text when a completed message lists no markers", () => {
    render(
      <I18nProvider>
        <Markdown text="Alpha [1]." citations={[citation]} markers={[]} />
      </I18nProvider>,
    );
    expect(screen.queryByRole("button", { name: "Citation 1" })).toBeNull();
    expect(document.body.textContent).toContain("Alpha [1].");
  });
  it("uses the completed message spans from the chat renderer", async () => {
    const Renderer = chatFeature.messageRenderers[0].component;
    const message = {
      ...makeMessage("😀[1] and also [1]"),
      markers: [{ marker: 1, start: 1, end: 4 }],
    };
    render(
      <I18nProvider>
        <Renderer message={message} onCitation={() => {}} sources={[]} />
      </I18nProvider>,
    );
    expect(
      await screen.findAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(1);
    expect(document.body.textContent).toContain("and also [1]");
  });
  it("keeps a running stream on its own decision until completion", async () => {
    const Renderer = chatFeature.messageRenderers[0].component;
    const message = {
      ...makeMessage("Alpha [1]."),
      status: "streaming" as const,
      markers: [],
    };
    render(
      <I18nProvider>
        <Renderer message={message} onCitation={() => {}} sources={[]} />
      </I18nProvider>,
    );
    expect(
      await screen.findAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(1);
  });
  it("keeps decoded placeholder-shaped character references as text without throwing", () => {
    const view = render(
      <I18nProvider>
        <Markdown text="&#x27E6;0&#x27E7;" citations={[citation]} markers={[]} />
      </I18nProvider>,
    );
    expect(screen.queryByRole("button", { name: "Citation 1" })).toBeNull();
    expect(document.body.textContent).toContain("⟦0⟧");

    for (const text of [
      "&#x27E6;99&#x27E7; [1]",
      "&#x27E6;0&#x27E7; [1]",
      "&#10214;0&#10215; [1]",
      "&lobrk;0&robrk; [1]",
    ]) {
      const start = text.indexOf("[1]");
      view.rerender(
        <I18nProvider>
          <Markdown text={text} citations={[citation]} />
        </I18nProvider>,
      );
      expect(
        screen.getAllByRole("button", { name: "Citation 1" }),
      ).toHaveLength(1);
      expect(document.body.textContent).toContain(
        text.includes("99") ? "⟦99⟧" : "⟦0⟧",
      );

      view.rerender(
        <I18nProvider>
          <Markdown
            text={text}
            citations={[citation]}
            markers={[{ marker: 1, start, end: start + 3 }]}
          />
        </I18nProvider>,
      );
      expect(
        screen.getAllByRole("button", { name: "Citation 1" }),
      ).toHaveLength(1);
      expect(document.body.textContent).toContain(
        text.includes("99") ? "⟦99⟧" : "⟦0⟧",
      );
    }
  });
  it("restores placeholders inside bare URLs, math, and skipped nodes to their original text", () => {
    const text =
      "See https://example.com/a[1] and $x [1] y$ and real [1].\n\n$$\ny [01] z\n$$";
    const view = render(
      <I18nProvider>
        <Markdown
          text={text}
          citations={[citation]}
          markers={[
            { marker: 1, start: 25, end: 28 },
            { marker: 1, start: 36, end: 39 },
            { marker: 1, start: 52, end: 55 },
            { marker: 1, start: 63, end: 67 },
          ]}
        />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(1);
    expect(document.body.textContent).not.toContain("⟦");
    expect(document.body.textContent).not.toContain("⟧");
    const link = screen.getByRole("link");
    expect(link).toHaveTextContent("https://example.com/a[1]");
    expect(link.getAttribute("href")).toBe("https://example.com/a%5B1%5D");
    const annotations = [
      ...document.querySelectorAll('annotation[encoding="application/x-tex"]'),
    ].map((node) => node.textContent);
    expect(annotations).toEqual(["x [1] y", "y [01] z"]);

    view.rerender(
      <I18nProvider>
        <Markdown
          text="See https://example.com/a[1] and $x [1] y$."
          citations={[citation]}
          markers={[
            { marker: 1, start: 25, end: 28 },
            { marker: 1, start: 36, end: 39 },
          ]}
        />
      </I18nProvider>,
    );
    expect(screen.queryByRole("button", { name: "Citation 1" })).toBeNull();
    expect(document.body.textContent).not.toContain("⟦");
    expect(document.body.textContent).not.toContain("⟧");
    expect(screen.getByRole("link")).toHaveTextContent(
      "https://example.com/a[1]",
    );
    expect(screen.getByRole("link").getAttribute("href")).toBe(
      "https://example.com/a%5B1%5D",
    );
    expect(
      document.querySelector('annotation[encoding="application/x-tex"]')
        ?.textContent,
    ).toBe("x [1] y");
  });
  it("renders tables and math without accepting raw HTML", () => {
    render(
      <I18nProvider>
        <Markdown
          text={
            "| A | B |\n| - | - |\n| 1 | 2 |\n\n$x^2$\n\n<script>alert(1)</script>"
          }
        />
      </I18nProvider>,
    );
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(document.querySelector(".katex")).toBeInTheDocument();
    expect(document.querySelector("script")).toBeNull();
  });
  it("shows citation 1 at both spans of a completed padded marker", async () => {
    const text = "A [01] and [1].";
    const markers = [
      { marker: 1, start: 2, end: 6 },
      { marker: 1, start: 11, end: 14 },
    ];
    const placed = render(
      <I18nProvider>
        <Markdown text={text} citations={[citation]} markers={markers} />
      </I18nProvider>,
    );
    expect(
      screen.getAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(2);
    expect(document.body.textContent).not.toContain("[01]");
    expect(document.body.textContent).not.toContain("[1]");
    placed.unmount();

    const Renderer = chatFeature.messageRenderers[0].component;
    const view = render(
      <I18nProvider>
        <Renderer
          message={{ ...makeMessage(text), markers }}
          onCitation={() => {}}
          sources={[]}
        />
      </I18nProvider>,
    );
    expect(
      await screen.findAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(2);
    view.unmount();
  });
  it("keeps both spans when a completed demo message is built from the text", async () => {
    const text = "A [01] and [1].";
    const message = makeMessage(text);
    expect(message.markers).toEqual([
      { marker: 1, start: 2, end: 6 },
      { marker: 1, start: 11, end: 14 },
    ]);
    const Renderer = chatFeature.messageRenderers[0].component;
    render(
      <I18nProvider>
        <Renderer message={message} onCitation={() => {}} sources={[]} />
      </I18nProvider>,
    );
    expect(
      await screen.findAllByRole("button", { name: "Citation 1" }),
    ).toHaveLength(2);
  });
  it("leaves a padded marker as text where a completed message has no span", () => {
    for (const text of [
      "See `a [01]` please.",
      "| [01] |\n| --- |\n| x |",
      "See \\[01] please.",
    ]) {
      const view = render(
        <I18nProvider>
          <Markdown text={text} citations={[citation]} markers={[]} />
        </I18nProvider>,
      );
      expect(screen.queryByRole("button", { name: "Citation 1" })).toBeNull();
      expect(document.body.textContent).toContain("[01]");
      view.unmount();
    }
  });
});
