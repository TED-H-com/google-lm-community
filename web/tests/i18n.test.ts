import { describe, it, expect } from "vitest";
import ts from "typescript";
import { catalogs, translate } from "../src/app/i18n";
const sourceFiles = import.meta.glob("../src/**/*.{ts,tsx}", {
  eager: true,
  query: "?raw",
  import: "default",
}) as Record<string, string>;
describe("interface translations", () => {
  it("selects English singular/plural and Chinese counts through the catalog", () => {
    for (const count of [0, 1, 2]) {
      expect(translate("en", "learn.sourceCount", { count })).toBe(`${count} source${count === 1 ? "" : "s"}`);
      expect(translate("en", "studio.originalPassages", { count })).toBe(`${count} original passage${count === 1 ? "" : "s"}`);
      expect(translate("zh-Hant", "studio.originalPassages", { count })).toBe(`${count} 段原始內容`);
    }
    expect(translate("en", "learn.backlogWaiting", { pending: 1, total: 2, days: 1, count: 1 })).toContain("~1 day at");
    expect(translate("en", "learn.backlogWaiting", { pending: 1, total: 2, days: 2, count: 2 })).toContain("~2 days at");
  });
  it("has identical, nonempty catalogs in English and Traditional Chinese", () => {
    expect(Object.keys(catalogs.en).sort()).toEqual(
      Object.keys(catalogs["zh-Hant"]).sort(),
    );
    for (const [key, value] of Object.entries(catalogs.en)) {
      expect(value.trim(), key).not.toBe("");
      expect(catalogs["zh-Hant"][key].trim(), key).not.toBe("");
    }
    expect(JSON.stringify(catalogs["zh-Hant"])).not.toMatch(
      /数据库|文件夹|设置|笔记本|来源/,
    );
  });
  it("resolves every literal translation key and forbids untranslated JSX prose", () => {
    for (const [path, source] of Object.entries(sourceFiles)) {
      if (path.includes("/mocks/") || path.endsWith("/mock.ts")) continue;
      for (const match of source.matchAll(/\bt\(['"]([^'"]+)['"]/g))
        expect(catalogs.en, `${path}: ${match[1]}`).toHaveProperty(match[1]);
      const ast = ts.createSourceFile(
        path,
        source,
        ts.ScriptTarget.Latest,
        true,
        ts.ScriptKind.TSX,
      );
      const visit = (node: ts.Node) => {
        if (ts.isJsxText(node) && /[A-Za-z\u3400-\u9fff]/u.test(node.text))
          throw new Error(`Untranslated JSX in ${path}: ${node.text.trim()}`);
        ts.forEachChild(node, visit);
      };
      visit(ast);
    }
  });
});
