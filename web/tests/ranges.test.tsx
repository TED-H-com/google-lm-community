import { afterEach, describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { I18nProvider } from "../src/app/i18n";
import { citation, makeSource } from "../src/mocks/data";
import { citationWindow, highlightRange } from "../src/features/sources/ranges";
import { sourceAPI } from "../src/features/sources/api";
import { SourceText } from "../src/features/sources/SourceText";
import { Viewer } from "../src/features/sources/Viewer";

describe("bounded source ranges", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("uses Unicode code points for emoji and characters outside the BMP", () => {
    const text = "前🌿𠮷引文後";
    const selected = { ...citation, char_start: 1, char_end: 4 };
    expect(
      highlightRange(
        {
          source_id: "x",
          version: 1,
          start: 0,
          end: 6,
          total_chars: 6,
          text,
          structure: null,
        },
        selected,
      ),
    ).toEqual({ before: "前", highlight: "🌿𠮷引", after: "文後" });
    expect(
      highlightRange(
        {
          source_id: "x",
          version: 2,
          start: 0,
          end: 6,
          total_chars: 6,
          text,
          structure: null,
        },
        selected,
      ).highlight,
    ).toBe("");
    expect(
      citationWindow({ ...citation, char_start: 30000, char_end: 30100 }),
    ).toEqual({ start: 29000, end: 37000 });
  });
  it("styles Markdown lines without changing stored characters or multi-line quote offsets", () => {
    const text =
      "### Heading 🌿𠮷\n| A | B |\n|---|---|\n```text\n  x = 1\n```\n- List item\n";
    const start = Array.from(text.slice(0, text.indexOf("🌿"))).length;
    const end = start + 20;
    const content = {
      source_id: "x",
      version: 1,
      start: 0,
      end: Array.from(text).length,
      total_chars: Array.from(text).length,
      text,
      structure: null,
    };
    const { container } = render(
      <SourceText
        content={content}
        citation={{ ...citation, char_start: start, char_end: end }}
        quoteLabel="Quote"
      />,
    );
    expect(container.querySelector(".source-text")!.textContent).toBe(text);
    expect(
      [...container.querySelectorAll("mark")]
        .map((m) => m.textContent)
        .join(""),
    ).toBe(Array.from(text).slice(start, end).join(""));
    expect(container.querySelectorAll(".source-heading")).toHaveLength(1);
    expect(container.querySelectorAll(".source-code")).toHaveLength(3);
  });
  it("highlights a range that starts inside a table cell and ends in the next paragraph", () => {
    const text =
      "| Metric | Finding |\n| --- | --- |\n| Canopy | Continuous shade 🌿𠮷 along routes |\n\nPedestrians wait longer at unshaded crossings.\n";
    const start = Array.from(text.slice(0, text.indexOf("Continuous"))).length;
    const end = Array.from(
      text.slice(0, text.indexOf("longer") + "longer".length),
    ).length;
    const expectedQuote = Array.from(text).slice(start, end).join("");
    const content = {
      source_id: "x",
      version: 1,
      start: 0,
      end: Array.from(text).length,
      total_chars: Array.from(text).length,
      text,
      structure: null,
    };
    const { container } = render(
      <SourceText
        content={content}
        citation={{
          ...citation,
          version: 1,
          char_start: start,
          char_end: end,
          quote: expectedQuote,
        }}
        quoteLabel="Quote"
      />,
    );
    expect(container.querySelector(".source-text")!.textContent).toBe(text);
    expect(container.querySelectorAll(".source-table-block")).toHaveLength(1);
    expect(container.querySelectorAll(".source-table-cell")).toHaveLength(4);
    expect(
      [...container.querySelectorAll("mark")]
        .map((m) => m.textContent)
        .join(""),
    ).toBe(expectedQuote);
  });
  it.each([
    ["   ", "Page 3"],
    ["　", "Page 3"],
    ["　Field notes  ", "Page 3 · Field notes"],
  ])(
    "trims citation heading %j in the viewer and footer",
    async (heading_path, location) => {
      const text = "x".repeat(200);
      vi.spyOn(sourceAPI, "get").mockResolvedValue(
        makeSource("Notes", "file", text),
      );
      vi.spyOn(sourceAPI, "versions").mockResolvedValue({
        items: [
          {
            version: 1,
            content_sha256: "x",
            extractor: "test",
            char_count: text.length,
            token_estimate: 1,
            created_at: "2026-01-01",
            is_current: true,
          },
        ],
      });
      vi.spyOn(sourceAPI, "content").mockResolvedValue({
        source_id: "x",
        version: 1,
        start: 0,
        end: text.length,
        total_chars: text.length,
        text,
        structure: null,
      });
      const { container } = render(
        <QueryClientProvider client={new QueryClient()}>
          <I18nProvider>
            <Tooltip.Provider>
              <Viewer
                nb="test"
                id="x"
                citation={{ ...citation, heading_path }}
              />
            </Tooltip.Provider>
          </I18nProvider>
        </QueryClientProvider>,
      );
      await screen.findByTestId("citation-highlight");
      expect(container.querySelector(".viewer-meta p.muted")?.textContent).toBe(
        location,
      );
      expect(container.querySelector(".range-footer span")?.textContent).toBe(
        `${location} · Part 1 of 1`,
      );
    },
  );

  it("requests the citation window, then replaces it with the next bounded range", async () => {
    const text = "x".repeat(30000) + "🌿𠮷引用" + "y".repeat(50000);
    const selected = {
      ...citation,
      char_start: 30000,
      char_end: 30004,
      quote: "🌿𠮷引用",
    };
    vi.spyOn(sourceAPI, "get").mockResolvedValue(makeSource("Long source"));
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "x",
          extractor: "test",
          char_count: 80004,
          token_estimate: 1,
          created_at: "2026-01-01",
          is_current: true,
        },
      ],
    });
    const content = vi
      .spyOn(sourceAPI, "content")
      .mockImplementation(async (_nb, _id, version, start = 0, end = 8000) => ({
        source_id: "x",
        version: version ?? 1,
        start,
        end,
        total_chars: 80004,
        text: Array.from(text).slice(start, end).join(""),
        structure: null,
      }));
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer nb="test" id="x" citation={selected} onClose={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("citation-highlight")).toHaveTextContent(
      "🌿𠮷引用",
    );
    expect(content.mock.calls[0].slice(2, 5)).toEqual([1, 29000, 37000]);
    // A reader can only turn the page once the current range is on screen.
    const next = async () => {
      const button = screen.getByRole("button", { name: "Next passage" });
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
    };
    await next();
    await waitFor(() => expect(content).toHaveBeenCalledTimes(2));
    expect(content.mock.calls[1].slice(2, 5)).toEqual([1, 37000, 45000]);
    await waitFor(() =>
      expect(document.querySelector(".source-text")).not.toBeNull(),
    );
    expect(
      document.querySelector(".source-text")!.textContent!.length,
    ).toBeLessThanOrEqual(8000);
    // The final explicit end must be the version's actual length, not start + 8000.
    for (let i = 0; i < 5; i++) {
      await next();
      await waitFor(() => expect(content).toHaveBeenCalledTimes(i + 3));
    }
    expect(content.mock.calls.at(-1)!.slice(2, 5)).toEqual([1, 77000, 80004]);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Next passage" }),
      ).toBeDisabled(),
    );
  });

  it("walks a multi-window document forward and back from a citation near the end and from 0 without overlap, showing section, page, and part labels", async () => {
    const totalChars = 60573;
    const chunks: string[] = Array.from({ length: totalChars }, () => "文");
    const put = (offset: number, s: string) => {
      const arr = Array.from(s);
      for (let i = 0; i < arr.length; i++) chunks[offset + i] = arr[i];
    };
    put(3000, "\n# 1. 氣候背景\n");
    put(10000, "\n## 1.1 觀測站\n");
    put(25000, "\n# 2. 綠廊規劃\n");
    put(48000, "# 3. 實測結果\n");
    const fullText = chunks.join("");

    const sections = [
      {
        char_start: 3001,
        char_end: 10001,
        heading: "1. 氣候背景",
        path: "1. 氣候背景",
      },
      {
        char_start: 10001,
        char_end: 25001,
        heading: "1.1 觀測站",
        path: "1. 氣候背景 > 1.1 觀測站",
      },
      {
        char_start: 25001,
        char_end: 48000,
        heading: "2. 綠廊規劃",
        path: "2. 綠廊規劃",
      },
      {
        char_start: 48000,
        char_end: totalChars,
        heading: "3. 實測結果",
        path: "3. 實測結果",
      },
    ];

    vi.spyOn(sourceAPI, "get").mockResolvedValue(
      makeSource("Urban report", "file", fullText, {
        media_type: "text/markdown",
      }),
    );
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "x",
          extractor: "markdown-v1",
          char_count: totalChars,
          token_estimate: 1000,
          created_at: "2026-01-01",
          is_current: true,
        },
      ],
    });
    const requestedRanges: Array<[number, number]> = [];
    vi.spyOn(sourceAPI, "content").mockImplementation(
      async (_nb, _id, version, start = 0, end = 8000) => {
        requestedRanges.push([start, end]);
        return {
          source_id: "x",
          version: version ?? 1,
          start,
          end,
          total_chars: totalChars,
          text: chunks.slice(start, end).join(""),
          structure: { format: "markdown", sections, open_fence: null },
        };
      },
    );

    // 1. Start from a citation at 54769–60573 of 60573 with heading_path: null (rebuilt from passage link)
    const nearEndCitation = {
      ...citation,
      version: 1,
      char_start: 54769,
      char_end: 60573,
      heading_path: null,
      page_from: null,
      page_to: null,
    };
    const { unmount } = render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer
              nb="test"
              id="x"
              citation={nearEndCitation}
              onClose={() => {}}
            />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );

    const footerLabel = () =>
      document.querySelector(".range-footer > span")?.textContent ?? "";
    const prevBtn = () =>
      screen.getByRole("button", { name: "Previous passage" });
    const nextBtn = () => screen.getByRole("button", { name: "Next passage" });

    const expectedFromCite = [
      "Part 1 of 8",
      "1. 氣候背景 · Part 2 of 8",
      "1. 氣候背景 > 1.1 觀測站 · Part 3 of 8",
      "1. 氣候背景 > 1.1 觀測站 · Part 4 of 8",
      "2. 綠廊規劃 · Part 5 of 8",
      "2. 綠廊規劃 · Part 6 of 8",
      "2. 綠廊規劃 · Part 7 of 8",
      "3. 實測結果 · Part 8 of 8",
    ];

    await waitFor(() => expect(footerLabel()).toBe(expectedFromCite[7]));
    expect(nextBtn()).toBeDisabled();

    // Walk backward from Part 8 to Part 1
    for (let idx = 6; idx >= 0; idx--) {
      await waitFor(() => expect(prevBtn()).toBeEnabled());
      fireEvent.click(prevBtn());
      await waitFor(() => expect(footerLabel()).toBe(expectedFromCite[idx]));
    }
    expect(prevBtn()).toBeDisabled();
    // Verify the first two windows [0, 5769] and [5769, 13769] do not overlap
    expect(requestedRanges.at(-1)).toEqual([0, 5769]);
    expect(requestedRanges.at(-2)).toEqual([5769, 13769]);

    // Walk forward from Part 1 to Part 8
    for (let idx = 1; idx <= 7; idx++) {
      await waitFor(() => expect(nextBtn()).toBeEnabled());
      fireEvent.click(nextBtn());
      await waitFor(() => expect(footerLabel()).toBe(expectedFromCite[idx]));
    }
    expect(nextBtn()).toBeDisabled();
    unmount();

    // 2. Start from 0 (no citation), walk forward to Part 8 and back to Part 1
    requestedRanges.length = 0;
    const expectedFromZero = [
      "Part 1 of 8",
      "1. 氣候背景 · Part 2 of 8",
      "1. 氣候背景 > 1.1 觀測站 · Part 3 of 8",
      "1. 氣候背景 > 1.1 觀測站 · Part 4 of 8",
      "2. 綠廊規劃 · Part 5 of 8",
      "2. 綠廊規劃 · Part 6 of 8",
      "3. 實測結果 · Part 7 of 8",
      "3. 實測結果 · Part 8 of 8",
    ];
    const { unmount: unmountZero } = render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer nb="test" id="x" onClose={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(footerLabel()).toBe(expectedFromZero[0]));
    expect(prevBtn()).toBeDisabled();
    for (let idx = 1; idx <= 7; idx++) {
      await waitFor(() => expect(nextBtn()).toBeEnabled());
      fireEvent.click(nextBtn());
      await waitFor(() => expect(footerLabel()).toBe(expectedFromZero[idx]));
    }
    expect(nextBtn()).toBeDisabled();
    for (let idx = 6; idx >= 0; idx--) {
      await waitFor(() => expect(prevBtn()).toBeEnabled());
      fireEvent.click(prevBtn());
      await waitFor(() => expect(footerLabel()).toBe(expectedFromZero[idx]));
    }
    expect(prevBtn()).toBeDisabled();
    unmountZero();

    // 3. PDF source with page units in structure shows Page number in footer
    vi.spyOn(sourceAPI, "get").mockResolvedValue(
      makeSource("Manual.pdf", "file", "x".repeat(12000), {
        media_type: "application/pdf",
      }),
    );
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "pdf",
          extractor: "pdfium-v1",
          char_count: 12000,
          token_estimate: 500,
          created_at: "2026-01-01",
          is_current: true,
        },
      ],
    });
    vi.spyOn(sourceAPI, "content").mockImplementation(
      async (_nb, _id, version, start = 0, end = 8000) => ({
        source_id: "pdf",
        version: version ?? 1,
        start,
        end,
        total_chars: 12000,
        text: "x".repeat(end - start),
        structure: {
          unit_kind: "page",
          units: [
            { page: 1, char_start: 0, char_end: 8000 },
            { page: 2, char_start: 8000, char_end: 12000 },
          ],
        },
      }),
    );
    const { unmount: unmountPdf } = render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer nb="test" id="pdf" onClose={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(footerLabel()).toBe("Page 1 · Part 1 of 2"));
    fireEvent.click(nextBtn());
    await waitFor(() => expect(footerLabel()).toBe("Page 2 · Part 2 of 2"));
    unmountPdf();
  });

  it("styles Markdown only when the source is Markdown and fence state is known, requires a delimiter row for tables, and keeps mid-cell highlights inline", async () => {
    // 1. Shell script / YAML source in Viewer must not style # comments as headings or pipes as tables
    vi.spyOn(sourceAPI, "get").mockResolvedValue(
      makeSource("deploy.sh", "file", "# shell comment\na | b | c\n", {
        media_type: "text/x-shellscript",
      }),
    );
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "sh",
          extractor: "plain-v1",
          char_count: 26,
          token_estimate: 10,
          created_at: "2026-01-01",
          is_current: true,
        },
      ],
    });
    vi.spyOn(sourceAPI, "content").mockResolvedValue({
      source_id: "sh",
      version: 1,
      start: 0,
      end: 26,
      total_chars: 26,
      text: "# shell comment\na | b | c\n",
      structure: null,
    });
    const { unmount: unmountSh } = render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer nb="test" id="sh" onClose={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(/# shell comment/);
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    unmountSh();
    vi.restoreAllMocks();

    // 2. Window starting at start > 0 inside an open fenced code block keeps # comment as code until fence closes
    const fencedWindowText =
      "# comment inside code\n```\n# Heading after fence\n";
    const { unmount: unmountFenced } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: 8000,
          end: 8000 + fencedWindowText.length,
          total_chars: 16000,
          text: fencedWindowText,
          structure: { format: "markdown", open_fence: "```" },
        }}
        quoteLabel="Cited passage"
      />,
    );
    const headings = screen.getAllByRole("heading");
    expect(headings).toHaveLength(1);
    expect(headings[0].textContent).toContain("Heading after fence");
    unmountFenced();

    // 3. Window starting at start > 0 when fence state is unknown (open_fence === undefined) does not guess Markdown styling
    const { unmount: unmountUnknownFence } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: 8000,
          end: 8030,
          total_chars: 16000,
          text: "# Maybe inside fence\n",
          structure: null,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(screen.queryByRole("heading")).toBeNull();
    unmountUnknownFence();

    // 4. Prose line with pipes without a delimiter row is not a table; real GFM table has inline mid-cell highlight
    const mdTableText =
      "| prose | pipes | only |\n\n| Col A | Col B |\n| --- | --- |\n| prefix cited suffix | ok |\n";
    const citeOffset = mdTableText.indexOf("cited");
    const { unmount: unmountTable } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: 0,
          end: mdTableText.length,
          total_chars: mdTableText.length,
          text: mdTableText,
          structure: { format: "markdown", open_fence: null },
        }}
        citation={{
          ...citation,
          version: 1,
          char_start: citeOffset,
          char_end: citeOffset + 5,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(screen.getAllByRole("table")).toHaveLength(1);
    const mark = screen.getByTestId("citation-highlight");
    expect(mark.textContent).toBe("cited");
    expect(mark.closest("[role='cell']")?.textContent).toBe(
      " prefix cited suffix |",
    );
    const fs = await import("node:fs");
    const path = await import("node:path");
    const css = fs.readFileSync(
      path.resolve(__dirname, "../src/styles/app.css"),
      "utf8",
    );
    const cellRule =
      css.match(/\.source-table-cell\s*\{[^}]*\}/)?.[0] ?? "";
    expect(cellRule).not.toMatch(/display:\s*flex/);
    unmountTable();

    // 5. Versioned extractors (-v2, html-v3, +ocr-v1, vision-ocr-v1) and closing fence with trailing text
    const { isMarkdownSource, scanCodeFenceStateBefore } = await import(
      "../src/features/sources/ranges"
    );
    expect(
      isMarkdownSource(makeSource("Doc", "file"), { extractor: "markdown-v2" }),
    ).toBe(true);
    expect(
      isMarkdownSource(makeSource("Doc", "file"), { extractor: "html-v3" }),
    ).toBe(true);
    expect(
      isMarkdownSource(makeSource("Doc", "file"), { extractor: "docx-v2" }),
    ).toBe(true);
    expect(
      isMarkdownSource(makeSource("Doc", "file"), { extractor: "plain-v2" }),
    ).toBe(false);
    expect(
      isMarkdownSource(makeSource("Doc", "file"), {
        extractor: "pdfium-v2+ocr-v1",
      }),
    ).toBe(false);
    expect(
      isMarkdownSource(makeSource("Doc", "file"), {
        extractor: "vision-ocr-v1",
      }),
    ).toBe(false);
    const nestedFence = "````markdown\n````python\nstill in fence\n````\nafter\n";
    expect(
      scanCodeFenceStateBefore(nestedFence, nestedFence.indexOf("still in fence")),
    ).toBe("````");
    expect(
      scanCodeFenceStateBefore(nestedFence, nestedFence.indexOf("after")),
    ).toBeNull();
  });

  it("never lays out a window fragment that starts or ends inside a line as a heading, code fence, table, or list item, preserving text and code-point offsets after emoji and 𠮷", async () => {
    const { enrichContentStructure } = await import(
      "../src/features/sources/ranges"
    );

    // 1. Mid-line # after emoji 🌿 and 𠮷 must not be drawn as a heading, while text and code-point offsets stay exact
    const docHash =
      "前導文字 🌿𠮷 討論 # Mid-line hash not a heading\n## Real Heading\nParagraph text.\n";
    const charsHash = Array.from(docHash);
    const startHash = Array.from(
      docHash.slice(0, docHash.indexOf("# Mid-line")),
    ).length;
    const endHash = charsHash.length;
    const windowTextHash = charsHash.slice(startHash, endHash).join("");
    const citeStartHash = startHash + 2;
    const citeEndHash = Array.from(
      docHash.slice(0, docHash.indexOf("Real Heading") + 4),
    ).length;
    const expectedCiteHash = charsHash
      .slice(citeStartHash, citeEndHash)
      .join("");
    const structHash = enrichContentStructure(
      charsHash,
      startHash,
      null,
      true,
      endHash,
    );
    expect(structHash.starts_mid_line).toBe(true);
    expect(structHash.ends_mid_line).toBe(false);
    expect(structHash.open_fence).toBeNull();

    const { container: cHash, unmount: uHash } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: startHash,
          end: endHash,
          total_chars: endHash,
          text: windowTextHash,
          structure: structHash,
        }}
        citation={{
          ...citation,
          version: 1,
          char_start: citeStartHash,
          char_end: citeEndHash,
          quote: expectedCiteHash,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(cHash.querySelector(".source-text")!.textContent).toBe(
      windowTextHash,
    );
    expect(
      [...cHash.querySelectorAll("mark")].map((m) => m.textContent).join(""),
    ).toBe(expectedCiteHash);
    const headingsHash = screen.getAllByRole("heading");
    expect(headingsHash).toHaveLength(1);
    expect(headingsHash[0]).toHaveAttribute("aria-level", "2");
    expect(headingsHash[0].textContent).toBe("## Real Heading\n");
    uHash();

    // 2. Mid-line ``` fence-like run after emoji 🌿 and 𠮷 must not open a code fence
    const docFence =
      "前導 🌿𠮷 說明 ```python inline fence-like run\n# Heading After Mid-Line Fence\n- Real list item\n";
    const charsFence = Array.from(docFence);
    const startFence = Array.from(
      docFence.slice(0, docFence.indexOf("```python")),
    ).length;
    const endFence = charsFence.length;
    const windowTextFence = charsFence.slice(startFence, endFence).join("");
    const structFence = enrichContentStructure(
      charsFence,
      startFence,
      null,
      true,
      endFence,
    );
    expect(structFence.starts_mid_line).toBe(true);
    expect(structFence.open_fence).toBeNull();

    const { container: cFence, unmount: uFence } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: startFence,
          end: endFence,
          total_chars: endFence,
          text: windowTextFence,
          structure: structFence,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(cFence.querySelector(".source-text")!.textContent).toBe(
      windowTextFence,
    );
    expect(cFence.querySelectorAll(".source-code")).toHaveLength(0);
    expect(cFence.querySelectorAll(".source-fence")).toHaveLength(0);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "# Heading After Mid-Line Fence\n",
    );
    expect(cFence.querySelectorAll(".source-list-line")).toHaveLength(1);
    uFence();

    // 3. Mid-line ``` inside an open code fence must not close the fence prematurely
    const docInFence =
      "```python\nprefix 🌿𠮷 ```\nstill_in_code = 1\n```\n# Heading After Real Close\n";
    const charsInFence = Array.from(docInFence);
    const startInFence = Array.from(
      docInFence.slice(0, docInFence.indexOf("```\nstill_in_code")),
    ).length;
    const endInFence = charsInFence.length;
    const windowTextInFence = charsInFence
      .slice(startInFence, endInFence)
      .join("");
    const structInFence = enrichContentStructure(
      charsInFence,
      startInFence,
      null,
      true,
      endInFence,
    );
    expect(structInFence.starts_mid_line).toBe(true);
    expect(structInFence.open_fence).toBe("```");

    const { container: cInFence, unmount: uInFence } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: startInFence,
          end: endInFence,
          total_chars: endInFence,
          text: windowTextInFence,
          structure: structInFence,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(cInFence.querySelectorAll(".source-code")).toHaveLength(3);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(
      "# Heading After Real Close\n",
    );
    uInFence();

    // 4. Mid-line list item, mid-line table header, and mid-line window end on a non-delimiter line
    const docListTable =
      "前導 🌿𠮷 - mid-line dash not list\nprefix 🌿𠮷 | A | B |\n| --- | --- |\n| 1 | 2 |\n";
    const charsLT = Array.from(docListTable);
    const startList = Array.from(
      docListTable.slice(0, docListTable.indexOf("- mid-line")),
    ).length;
    const structList = enrichContentStructure(
      charsLT,
      startList,
      null,
      true,
      charsLT.length,
    );
    const { container: cList, unmount: uList } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: startList,
          end: charsLT.length,
          total_chars: charsLT.length,
          text: charsLT.slice(startList).join(""),
          structure: structList,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(cList.querySelectorAll(".source-list-line")).toHaveLength(0);
    uList();

    const startMidTable = Array.from(
      docListTable.slice(0, docListTable.indexOf("| A | B |")),
    ).length;
    const structMidTable = enrichContentStructure(
      charsLT,
      startMidTable,
      null,
      true,
      charsLT.length,
    );
    const { unmount: uMidTable } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: startMidTable,
          end: charsLT.length,
          total_chars: charsLT.length,
          text: charsLT.slice(startMidTable).join(""),
          structure: structMidTable,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(screen.queryByRole("table")).toBeNull();
    uMidTable();

    const docTruncatedTable =
      "| Col 1 | Col 2 |\n| --- | --- | trailing text not delimiter\n";
    const charsTrunc = Array.from(docTruncatedTable);
    const endTrunc = Array.from(
      docTruncatedTable.slice(
        0,
        docTruncatedTable.indexOf(" trailing text not delimiter"),
      ),
    ).length;
    const structTrunc = enrichContentStructure(
      charsTrunc,
      0,
      null,
      true,
      endTrunc,
    );
    expect(structTrunc.starts_mid_line).toBe(false);
    expect(structTrunc.ends_mid_line).toBe(true);
    const { unmount: uTrunc } = render(
      <SourceText
        markdown={true}
        content={{
          source_id: "md",
          version: 1,
          start: 0,
          end: endTrunc,
          total_chars: charsTrunc.length,
          text: charsTrunc.slice(0, endTrunc).join(""),
          structure: structTrunc,
        }}
        quoteLabel="Cited passage"
      />,
    );
    expect(screen.queryByRole("table")).toBeNull();
    uTrunc();
  });
});

for (const format of ["markdown", "plain"] as const) {
  for (const fragment of ["# Heading", "```js", "- item", "| cell |\n| --- |\n"]) {
    it(`keeps a mid-line ${format} fragment literal: ${JSON.stringify(fragment)}`, () => {
      const prefix = "前🌿𠮷文字 ";
      const start = Array.from(prefix).length;
      const end = start + Array.from(fragment).length;
      const { container, unmount } = render(<SourceText content={{
        source_id: "window", version: 1, start, end, total_chars: end,
        text: fragment,
        structure: { format, open_fence: null, starts_mid_line: true, ends_mid_line: false },
      }} citation={{ ...citation, version: 1, char_start: start, char_end: end }} quoteLabel="Quote" />);
      expect(container.querySelector(".source-text")!.textContent).toBe(fragment);
      expect([...container.querySelectorAll("mark")].map(el => el.textContent).join("")).toBe(fragment);
      expect(container.querySelector(".source-heading, .source-fence, .source-list-line, .source-table-row")).toBeNull();
      unmount();
    });
  }
}
