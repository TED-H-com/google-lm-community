import { execFileSync } from "node:child_process";
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Markdown } from "../src/components/Markdown";

const examples = [
  "Visit https://outside.example/path and www.outside.example [click](https://outside.example)",
  "[guide](javascript:alert(1)) <https://outside.example> ![image](https://outside.example/a.png)",
  "來源 😀𠮷 https://outside.example/資料?key=value",
  "Contact research.team+notes@example.org and see HTTPS://outside.example/`code``",
  "Literal <tag> &amp; $x$ **bold** [brackets] and https://outside.example/a_(b)",
];
const encoded: string[] = JSON.parse(
  execFileSync(
    "uv",
    [
      "--directory",
      "../server",
      "run",
      "python",
      "-c",
      "import json, sys; from glm.learn.digest import markdown_text; print(json.dumps([markdown_text(s) for s in json.loads(sys.argv[1])]))",
      JSON.stringify(examples),
    ],
    { encoding: "utf8", timeout: 30000, stdio: ["ignore", "pipe", "pipe"] },
  ),
);

describe("server digest text in the production Markdown renderer", () => {
  for (const [index, original] of examples.entries()) {
    it(`keeps outside text literal and only the explicit citation clickable (${index})`, () => {
      const passage = "/n/test/passage?source=s&version=1&start=0&end=3";
      const { container } = render(
        <Markdown text={`${encoded[index]} [1](${passage})`} />,
      );
      const links = container.querySelectorAll("a");
      expect(links).toHaveLength(1);
      expect(links[0]).toHaveAttribute("href", passage);
      expect(container.querySelectorAll("img, .katex, strong")).toHaveLength(0);
      expect(container.textContent).toBe(`${original} 1`);
      // Source titles use the same literal text inside an application-generated link.
      const title = render(
        <Markdown text={`[${encoded[index]}](${passage})`} />,
      ).container;
      expect(title.querySelectorAll("a")).toHaveLength(1);
      expect(title.querySelector("a")).toHaveAttribute("href", passage);
      expect(title.textContent).toBe(original);
    });
  }
});
