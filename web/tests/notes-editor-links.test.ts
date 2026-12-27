import { describe, it, expect } from "vitest";
import {
  codePoints,
  parsePassageLink,
  passageLink,
  quoteMarkdown,
} from "../src/features/notes-editor/links";
describe("portable note passages", () => {
  it("keeps code point ranges intact across relative and absolute links", () => {
    const text = "甲😀𠮷乙";
    expect(codePoints(text.slice(0, 5))).toBe(3);
    const target = {
      nb: "臺灣",
      source: "SOURCE",
      version: 3,
      start: 1,
      end: 3,
    };
    const relative = passageLink(target);
    expect(parsePassageLink(relative)).toEqual(target);
    expect(parsePassageLink(`https://example.test/prefix${relative}`)).toEqual(
      target,
    );
    expect(
      quoteMarkdown(
        Array.from(text).slice(1, 3).join(""),
        "[source]",
        relative,
      ),
    ).toContain("> 😀𠮷\n>\n> — [\\[source\\]]");
  });
  it("rejects invalid addresses and impossible ranges", () => {
    for (const link of [
      "javascript:alert(1)",
      "/n/test/passage?source=X&version=0&start=0&end=1",
      "/n/test/passage?source=X&version=1&start=3&end=2",
      "/n/test/passage?source=X&version=1&end=2",
    ])
      expect(parsePassageLink(link)).toBeNull();
  });
});
