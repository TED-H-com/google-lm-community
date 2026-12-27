import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const tokensPath = path.join(root, "src/styles/tokens.css");
const tokensText = fs.readFileSync(tokensPath, "utf-8");
const defined = new Set(
  [...tokensText.matchAll(/(--glm-[a-zA-Z0-9_-]+)\s*:/g)].map((m) => m[1]),
);

const missing = [];
function walk(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full);
    else if (entry.name.endsWith(".css")) {
      const lines = fs.readFileSync(full, "utf-8").split("\n");
      lines.forEach((line, idx) => {
        for (const m of line.matchAll(/var\(\s*(--glm-[a-zA-Z0-9_-]+)/g)) {
          if (!defined.has(m[1])) {
            missing.push(
              `${path.relative(root, full)}:${idx + 1}: undefined token ${m[1]}`,
            );
          }
        }
      });
    }
  }
}

walk(path.join(root, "src"));
if (missing.length > 0) {
  console.error(missing.join("\n"));
  process.exit(1);
}
