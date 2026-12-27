import { describe, expect, it } from "vitest";
import {
  passageTarget,
  withinPassage,
} from "../src/features/workspace/PassageLink";

describe("the address of a cited passage", () => {
  it("reads source, version and a code-point range", () => {
    expect(
      passageTarget(
        "?source=01M80000000000000000000001&version=2&start=10&end=42",
      ),
    ).toEqual({
      source: "01M80000000000000000000001",
      version: 2,
      start: 10,
      end: 42,
      page: undefined,
    });
    expect(
      passageTarget("?source=S1&version=1&start=0&end=1&page=3")?.page,
    ).toBe(3);
  });
  it("refuses anything that is not an exact range", () => {
    for (const search of [
      "",
      "?chunk_id=01M80000000000000000000021&start=1&end=2",
      "?source=S1&version=0&start=0&end=1",
      "?source=S1&version=1&start=3&end=2",
      "?source=S1&version=1&end=2",
      "?source=S1&version=1&start=-1&end=2",
      "?source=S1&version=1&start=0&end=1e3",
      "?source=S1&version=1&start=0&end=200001",
      "?source=..%2F..%2Fx&version=1&start=0&end=1",
    ])
      expect(passageTarget(search), search).toBeUndefined();
  });
  it("keeps a narrower range of an old passage-id link and nothing wider", () => {
    const passage = {
      source_id: "S1",
      version: 3,
      char_start: 100,
      char_end: 180,
      page_from: 2,
    };
    expect(withinPassage(passage, "?chunk_id=C&start=110&end=120")).toEqual({
      source: "S1",
      version: 3,
      start: 110,
      end: 120,
      page: 2,
    });
    for (const search of [
      "?chunk_id=C",
      "?chunk_id=C&start=90&end=120",
      "?chunk_id=C&start=110&end=181",
      "?chunk_id=C&start=120&end=110",
    ])
      expect(withinPassage(passage, search), search).toMatchObject({
        start: 100,
        end: 180,
      });
  });
});
