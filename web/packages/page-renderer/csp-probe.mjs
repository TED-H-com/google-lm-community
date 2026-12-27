import { chromium } from "@playwright/test";
import { createServer } from "node:http";
import { render, SCRIPT_HASH } from "./index.js";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
const server = createServer((req, res) => {
  const origin = `http://${req.headers.host}`;
  const doc = render({
    draft: "# Probe\n## A Result\nThe bridge reports height.",
    options: { lang: "en", parentOrigin: origin },
  });
  const policy = `default-src 'none'; script-src 'self'${req.url === "/allowed" ? ` '${SCRIPT_HASH}'` : ""}; style-src 'unsafe-inline'; frame-src 'self'`;
  res.writeHead(200, {
    "Content-Type": "text/html",
    "Content-Security-Policy": policy,
  });
  res.end(
    `<iframe sandbox="allow-scripts" srcdoc="${doc.html.replaceAll("&", "&amp;").replaceAll('"', "&quot;")}"></iframe>`,
  );
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const browser = await chromium.launch();
const port = server.address().port;
const results = [];
try {
  for (const path of ["/blocked", "/allowed"]) {
    const page = await browser.newPage();
    const violations = [];
    page.on("console", (m) => {
      if (m.type() === "error") violations.push(m.text());
    });
    await page.addInitScript(() => {
      window.probe = [];
      addEventListener("message", (e) => window.probe.push(e.data));
    });
    await page.goto(`http://127.0.0.1:${port}${path}`);
    await page.waitForTimeout(250);
    results.push({
      path,
      messages: await page.evaluate(() => window.probe),
      violations,
    });
    await page.close();
  }
} finally {
  await browser.close();
  await new Promise((r) => server.close(r));
}
if (
  results[0].messages.length ||
  !results[1].messages.some((m) => m.type === "height")
)
  throw new Error("CSP expectation failed");
const shots = process.env.GLM_SHOTS_DIR ?? path.resolve("test-results/shots");
await mkdir(shots, { recursive: true });
await writeFile(
  path.join(shots, "csp-probe.json"),
  JSON.stringify({ scriptHash: SCRIPT_HASH, results }, null, 2),
);
console.log(
  JSON.stringify({
    blocked: results[0].messages.length,
    allowed: results[1].messages.length,
    scriptHash: SCRIPT_HASH,
  }),
);
