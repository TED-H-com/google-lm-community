import { test } from "node:test";
import assert from "node:assert/strict";
import { checkBudget } from "./check-bundle.mjs";

const manifest = {
  "index.html": {
    isEntry: true,
    file: "entry.js",
    imports: ["react", "shared"],
    dynamicImports: ["editor"],
  },
  react: { file: "react.js", imports: ["shared"] },
  shared: { file: "shared.js", imports: ["react"] },
  editor: { file: "editor.js" },
};
const sizes = {
  "entry.js": 440_000,
  "react.js": 210_000,
  "shared.js": 10_000,
  "editor.js": 1_400_000,
};
test("counts eager JS once, handles cycles, and excludes lazy chunks", () => {
  assert.deepEqual(
    checkBudget(manifest, (file) => sizes[file]),
    [{ file: "entry.js", bytes: 440_000, startup: 660_000 }],
  );
});
test("rejects entry growth and eager dependency growth", () => {
  assert.throws(
    () =>
      checkBudget(manifest, (file) =>
        file === "entry.js" ? 450_001 : sizes[file],
      ),
    /entry 450001/,
  );
  assert.throws(
    () =>
      checkBudget(manifest, (file) =>
        file === "shared.js" ? 100_000 : sizes[file],
      ),
    /eager JS 750000/,
  );
  assert.throws(() => checkBudget({}, () => 0), /No entry/);
});
