import { readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

// Decimal bytes, minified, before compression. Keep the entry below the 450 kB goal;
// also bound all eager JS so moving code into another eager chunk cannot hide growth.
export function checkBudget(
  manifest,
  size,
  entryLimit = 450_000,
  startupLimit = 700_000,
) {
  const entries = Object.entries(manifest).filter(([, chunk]) => chunk.isEntry);
  if (!entries.length) throw new Error("No entry chunks in the Vite manifest");
  const results = [];
  for (const [key, entry] of entries) {
    const visited = new Set();
    const files = new Set();
    function visit(name) {
      if (visited.has(name)) return;
      visited.add(name);
      const chunk = manifest[name];
      if (!chunk) throw new Error(`Missing manifest chunk: ${name}`);
      if (chunk.file.endsWith(".js")) files.add(chunk.file);
      for (const dependency of chunk.imports ?? []) visit(dependency);
    }
    visit(key);
    const bytes = size(entry.file);
    const startup = [...files].reduce((total, file) => total + size(file), 0);
    if (bytes > entryLimit || startup > startupLimit)
      throw new Error(
        `${entry.file}: entry ${bytes}/${entryLimit} bytes; eager JS ${startup}/${startupLimit} bytes`,
      );
    results.push({ file: entry.file, bytes, startup });
  }
  return results;
}

if (
  process.argv[1] &&
  resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  const dist = resolve(import.meta.dirname, "../dist");
  const manifest = JSON.parse(
    readFileSync(resolve(dist, ".vite/manifest.json"), "utf8"),
  );
  for (const result of checkBudget(
    manifest,
    (file) => statSync(resolve(dist, file)).size,
  ))
    console.log(
      `Bundle budget: ${result.file} ${result.bytes}/450000 bytes; eager JS ${result.startup}/700000 bytes`,
    );
}
