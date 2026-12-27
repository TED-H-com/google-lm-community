import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import path from "node:path";
const inventory = JSON.parse(
  execFileSync("pnpm", ["licenses", "list", "--prod", "--json"], {
    encoding: "utf8",
  }),
);
const texts = [readFileSync("../THIRD_PARTY_NOTICES.md", "utf8")];
for (const [license, items] of Object.entries(inventory))
  for (const item of items) {
    texts.push(
      `\n${"=".repeat(72)}\n${item.name} ${item.versions.join(", ")} (${license})\n`,
    );
    for (const directory of item.paths)
      for (const name of readdirSync(directory).filter((n) =>
        /^(licen[cs]e|copying|notice)([.-]|$)/i.test(n),
      )) {
        const file = path.join(directory, name);
        try {
          texts.push(readFileSync(file, "utf8"));
        } catch {
          /* Some packages use a LICENSE directory. */
        }
      }
  }
for (const font of ["inter", "source-code-pro"]) {
  const file = `node_modules/@toeverything/theme/fonts/${font}/OFL.txt`;
  if (existsSync(file))
    texts.push(`\nFont: ${font}\n${readFileSync(file, "utf8")}`);
}
writeFileSync("dist/THIRD_PARTY_NOTICES.txt", texts.join("\n"));
