import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { Studio } from "../src/features/studio/Studio";
import { ParametersSheet } from "../src/features/studio/Parameters";
import { ArtifactViewer } from "../src/features/studio/Viewer";
import {
  studioAPI,
  type Artifact,
  type Summary,
} from "../src/features/studio/api";
import type { ReactNode } from "react";
afterEach(() => vi.restoreAllMocks());
function mount(child: ReactNode, language = "en") {
  localStorage.setItem("glm.language", language);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <I18nProvider>{child}</I18nProvider>
    </QueryClientProvider>,
  );
}
describe("Studio states", () => {
  it.each([
    ["list", "en", "queued", "Queued"],
    ["viewer", "en", "queued", "Queued"],
    ["viewer", "en", "running", "Generating"],
    ["viewer", "zh-Hant", "queued", "待處理"],
    ["viewer", "zh-Hant", "running", "產生中"],
  ] as const)(
    "shows stored state without progress in the %s (%s, %s) when a job is absent",
    async (view, language, state, label) => {
      const artifact: Artifact = {
        id: "restored",
        kind: "briefing",
        title: "Restored briefing",
        language: "en",
        provenance: "derived",
        state,
        job_id: null,
        progress: null,
        parameters: {},
        citations: [],
        content: {},
        accounting: {},
        parts: [],
      };
      if (view === "list") {
        vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
        vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
        vi.spyOn(studioAPI, "list").mockResolvedValue([artifact]);
        mount(<Studio nb="test" />);
      } else {
        const action = vi.spyOn(studioAPI, "action").mockResolvedValue({});
        const refresh = vi.fn();
        mount(
          <ArtifactViewer
            nb="test"
            artifact={artifact}
            onCitation={() => {}}
            onRefresh={refresh}
            onDelete={() => {}}
            onRegenerate={() => {}}
          />,
          language,
        );
        const en = language === "en";
        const cancel = screen.getByRole("button", {
          name: en ? "Cancel generation" : "取消產生",
        });
        expect(cancel).toBeEnabled();
        expect(
          screen.getByRole("button", { name: en ? "Delete artifact" : "刪除產出" }),
        ).toBeEnabled();
        expect(
          screen.getByText(en ? "No completed content yet" : "尚無已完成的內容"),
        ).toBeVisible();
        fireEvent.click(cancel);
        await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
        expect(action).toHaveBeenCalledWith("test", artifact.id, "cancel");
      }
      expect(await screen.findByText(artifact.title)).toBeVisible();
      expect(screen.getByText(label)).toBeVisible();
      expect(screen.queryByRole("progressbar")).toBeNull();
      expect(screen.queryByText(/0%/)).toBeNull();
    },
  );
  it("moves from loading to a useful empty state", async () => {
    vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
    let complete!: (v: Summary[]) => void;
    vi.spyOn(studioAPI, "list").mockImplementation(
      () =>
        new Promise((resolve) => {
          complete = resolve;
        }),
    );
    mount(<Studio nb="test" />);
    expect(screen.getAllByRole("status").length).toBeGreaterThan(0);
    await act(async () => complete([]));
    expect(await screen.findByText("Your studio starts here")).toBeVisible();
  });
  it("reports request failures and offers retry", async () => {
    vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
    vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
    vi.spyOn(studioAPI, "list").mockRejectedValue(
      new Error("Notebook unavailable"),
    );
    mount(<Studio nb="test" />);
    expect(await screen.findByText("Notebook unavailable")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  });
  it("keeps generation disabled until an original source is available", async () => {
    vi.spyOn(studioAPI, "sources").mockResolvedValue([]);
    mount(
      <ParametersSheet
        nb="test"
        kind="briefing"
        onClose={() => {}}
        onCreated={() => {}}
      />,
    );
    expect(
      await screen.findByText(
        "Add an original source and wait for ingestion before generating.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Generate" })).toBeDisabled();
  });
  it("checks trimmed, unique Unicode columns before estimating or generating", async () => {
    vi.spyOn(studioAPI, "sources").mockResolvedValue([
      { id: "s", title: "Original" },
    ]);
    const estimate = vi
      .spyOn(studioAPI, "estimate")
      .mockImplementation(() => new Promise(() => {}));
    const make = vi
      .spyOn(studioAPI, "make")
      .mockImplementation(() => new Promise(() => {}));
    mount(
      <ParametersSheet
        nb="test"
        kind="extraction"
        onClose={() => {}}
        onCreated={() => {}}
      />,
    );
    const fields = screen.getByRole("textbox", { name: /Columns/ });
    const submit = screen.getByRole("button", { name: "Generate" });
    await screen.findByText(/1 selected/);
    expect(submit).toBeDisabled();
    for (const value of [
      "  ",
      "Price\n Price ",
      "𠮷".repeat(81),
      Array.from({ length: 13 }, (_, i) => String(i)).join("\n"),
    ]) {
      fireEvent.change(fields, { target: { value } });
      expect(fields).toHaveAttribute("aria-invalid", "true");
      expect(submit).toBeDisabled();
      fireEvent.submit(submit.closest("form")!);
    }
    expect(estimate).not.toHaveBeenCalled();
    expect(make).not.toHaveBeenCalled();
    const valid = [
      "𠮷".repeat(80),
      ...Array.from({ length: 11 }, (_, i) => String(i)),
    ];
    fireEvent.change(fields, { target: { value: valid.join("\n") } });
    await waitFor(() => expect(estimate).toHaveBeenCalledOnce());
    expect(estimate.mock.calls[0][1].parameters.fields).toEqual(valid);
    expect(submit).toBeEnabled();
  });
  it.each(["cancelled", "failed", "ready"])(
    "shows a fallback for %s extraction without a table",
    (state) => {
      const artifact: Artifact = {
        id: "partial",
        title: "Partial table",
        language: "en",
        kind: "extraction",
        state,
        progress: { fraction: 0.5 },
        provenance: "derived",
        parameters: { fields: ["Price"] },
        content: {
          table: state === "cancelled" ? null : [],
          sections: [
            {
              id: "Price",
              units: [{ text: "Rejected", refs: [], provenance: "derived" }],
            },
          ],
        },
        citations: [],
        accounting: {},
        parts: [],
      };
      mount(
        <ArtifactViewer
          nb="test"
          artifact={artifact}
          onCitation={() => {}}
          onRefresh={() => {}}
          onDelete={() => {}}
          onRegenerate={() => {}}
        />,
      );
      expect(screen.getByText("No completed content yet")).toBeVisible();
      expect(screen.queryByText("Rejected")).toBeNull();
      expect(screen.queryByRole("table")).toBeNull();
      if (state !== "ready")
        expect(screen.getByRole("button", { name: /Resume/ })).toBeEnabled();
    },
  );
  it("preserves comma-separated comparison input while typing", async () => {
    vi.spyOn(studioAPI, "sources").mockResolvedValue([
      { id: "source", title: "Original" },
    ]);
    mount(
      <ParametersSheet
        nb="test"
        kind="comparison"
        onClose={() => {}}
        onCreated={() => {}}
      />,
    );
    const things = screen.getByLabelText("Things to compare (comma separated)");
    fireEvent.change(things, { target: { value: "A, " } });
    expect(things).toHaveValue("A, ");
    fireEvent.change(things, { target: { value: "A, B" } });
    expect(things).toHaveValue("A, B");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Generate" })).toBeEnabled(),
    );
  });
  it("renders citation chips exclusively from unit.refs and surfaces unverified units", () => {
    const artifact: Artifact = {
      id: "art-1",
      kind: "briefing",
      title: "Briefing",
      language: "en",
      provenance: "derived",
      state: "ready",
      progress: {},
      last_error: null,
      parameters: {},
      citations: [
        {
          marker: 1,
          chunk_id: "c1",
          source_id: "s1",
          source_title: "Source One",
          source_kind: "file",
          version: 1,
          char_start: 0,
          char_end: 20,
          page_from: null,
          page_to: null,
          heading_path: null,
          quote: "First passage text",
          provenance: "original",
          approved: false,
          available: true,
        },
        {
          marker: 2,
          chunk_id: "c2",
          source_id: "s2",
          source_title: "Source Two",
          source_kind: "file",
          version: 1,
          char_start: 0,
          char_end: 20,
          page_from: null,
          page_to: null,
          heading_path: null,
          quote: "Second passage text",
          provenance: "original",
          approved: false,
          available: true,
        },
      ],
      content: {
        view: "document",
        sections: [
          {
            id: "summary",
            units: [
              {
                text: "Contains literal [2] and array[2] in prose.",
                provenance: "derived",
                refs: [1],
                unverified: true,
              },
            ],
          },
        ],
      },
      accounting: {},
      parts: [],
    };
    mount(
      <ArtifactViewer
        nb="test"
        artifact={artifact}
        onCitation={() => {}}
        onRefresh={() => {}}
        onDelete={() => {}}
        onRegenerate={() => {}}
      />,
    );
    expect(screen.getByRole("button", { name: "Citation 1" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Citation 2" })).toBeNull();
    expect(screen.getByRole("button", { name: "Citation 1" }).closest("p")).toHaveTextContent("Contains literal");
    expect(screen.getByTestId("unit-unverified")).toHaveTextContent(
      "Unverified against cited passage",
    );
  });
  it("delegates citations to openSource and refreshes source caches when saving a note", async () => {
    const artifact: Artifact = {
      id: "art-1",
      kind: "briefing",
      title: "Street heat briefing",
      language: "en",
      provenance: "derived",
      state: "ready",
      progress: {},
      last_error: null,
      parameters: {},
      citations: [
        {
          marker: 1,
          chunk_id: "c1",
          source_id: "s1",
          source_title: "Source One",
          source_kind: "file",
          version: 1,
          char_start: 0,
          char_end: 20,
          page_from: null,
          page_to: null,
          heading_path: null,
          quote: "First passage text",
          provenance: "original",
          approved: false,
          available: true,
        },
      ],
      content: {
        view: "document",
        sections: [
          {
            id: "summary",
            units: [{ text: "Key finding.", refs: [1], provenance: "derived" }],
          },
        ],
      },
      accounting: {},
      parts: [],
    };
    vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
    vi.spyOn(studioAPI, "list").mockResolvedValue([artifact]);
    vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
    vi.spyOn(studioAPI, "get").mockResolvedValue(artifact);
    vi.spyOn(studioAPI, "action").mockResolvedValue({
      source_id: "note-1",
      job_id: "job-1",
      duplicate: false,
    });
    const openSource = vi.fn();
    localStorage.setItem("glm.language", "en");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Studio nb="test" openSource={openSource} />
        </I18nProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByText("Street heat briefing"));
    const citeBtn = await screen.findByRole("button", { name: "Citation 1" });
    fireEvent.click(citeBtn);
    expect(openSource).toHaveBeenCalledWith("s1", artifact.citations[0]);
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Save as note" }));
    await waitFor(() =>
      expect(studioAPI.action).toHaveBeenCalledWith("test", "art-1", "note"),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["sources", "test"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["editor-notes", "test"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["studio-sources", "test"],
    });
  });
  it("validates Studio mock bodies against generated OpenAPI schemas", async () => {
    const { validateBody } = await import("../src/mocks/validation");
    expect(
      validateBody("Create", {
        kind: "briefing",
        title: "Valid",
        language: "en",
        parameters: { length: "standard" },
      }),
    ).toBeNull();
    expect(
      validateBody("Create", {
        kind: "not_a_kind",
      }),
    ).not.toBeNull();
    expect(
      validateBody("Template", {
        title: "",
        instruction: "valid",
      }),
    ).not.toBeNull();
  });
  it("surfaces unverified badge with studio-unverified class in audio_overview transcript and uses job notification wording", async () => {
    const en = await import("../src/features/studio/locales/en.json");
    expect(en.default["studio.scheduleHelp"]).toContain("job notification");
    expect(en.default["studio.scheduleHelp"]).not.toContain(
      "digest notification",
    );

    const audioArt: Artifact = {
      id: "art-audio-1",
      kind: "audio_overview",
      title: "Audio Overview",
      language: "en",
      provenance: "derived",
      state: "ready",
      progress: {},
      last_error: null,
      parameters: {},
      citations: [],
      content: {
        view: "audio_overview",
        sections: [{ id: "summary", units: [{ text: "Turn 1", refs: [1], provenance: "derived" }] }],
        audio: {
          enabled: true,
          provider: "fake",
          duration: 4,
          bytes: 100,
          chapters: [{ title: "Ch 1", start: 0 }],
          transcript: [
            {
              text: "Turn with unverified figure 35%.",
              provenance: "derived",
              refs: [1],
              name: "Alex",
              start: 0,
              end: 2,
              unverified: true,
              unverified_reason: "figure 35 not found in cited passages",
            },
          ],
        },
      },
      accounting: {},
      parts: [],
    };
    mount(
      <ArtifactViewer
        nb="test"
        artifact={audioArt}
        onCitation={() => {}}
        onRefresh={() => {}}
        onDelete={() => {}}
        onRegenerate={() => {}}
      />,
    );
    const badge = screen.getByTestId("unit-unverified");
    expect(badge).toHaveClass("studio-unverified");
    expect(badge).toHaveTextContent("figure 35 not found in cited passages");
    expect(screen.getByRole("button", { name: /Not spoken/ })).toBeDisabled();
  });
});
