import { test, expect, type Page } from "../browser-fixtures";
import http from "node:http";
import { execFileSync } from "node:child_process";
import type { AddressInfo } from "node:net";
import type { Source } from "../../src/api/types";

const nb = process.env.GLM_E2E_NOTEBOOK ?? "live";
const base = `/api/v1/notebooks/${nb}`;
const baselineTitle = "Taipei transit shade baseline";
const baselineText =
  "Continuous shade along Taipei transit routes reduces pedestrian heat exposure 🌿𠮷.";
const candidateTitle = "Taipei shade corridor study · 臺北連續遮蔭走廊研究";
const candidateBody = `# ${candidateTitle}\n\n${baselineText}\n`;

async function sources(page: Page): Promise<Source[]> {
  return (await (await page.request.get(`${base}/sources?limit=200`)).json())
    .items;
}

test.describe("learning live flow @live", () => {
  test("watch intake and an older digest citation survive scheduled refresh and retention", async ({
    page,
  }) => {
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      return ["127.0.0.1", "localhost"].includes(url.hostname)
        ? route.continue()
        : route.abort();
    });

    let feedPort = 0;
    let baselineRevision = 1;
    const server = http.createServer((req, res) => {
      if (req.url === "/baseline") {
        res.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
        res.end(
          baselineRevision === 1
            ? baselineText
            : "Updated route: the old corridor is closed 😀𠮷.",
        );
        return;
      }
      if (req.url === "/feed.xml") {
        res.writeHead(200, {
          "content-type": "application/rss+xml; charset=utf-8",
        });
        res.end(`<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Taipei Shade Updates</title>
    <link>http://127.0.0.1:${feedPort}/</link>
    <description>Shade research updates</description>
    <item>
      <title>${candidateTitle}</title>
      <link>http://127.0.0.1:${feedPort}/article</link>
      <guid>entry-shade-corridor-1</guid>
      <description>${baselineText}</description>
    </item>
  </channel>
</rss>`);
        return;
      }
      if (req.url === "/article") {
        res.writeHead(200, {
          "content-type": "text/markdown; charset=utf-8",
        });
        res.end(candidateBody);
        return;
      }
      res.writeHead(404);
      res.end("not found");
    });

    await new Promise<void>((resolve) =>
      server.listen(0, "127.0.0.1", () => resolve()),
    );
    feedPort = (server.address() as AddressInfo).port;
    const initialIds = new Set((await sources(page)).map((s) => s.id));
    const initialPolicy = await (
      await page.request.get(`${base}/learn/settings`)
    ).json();

    try {
      const createdRes = await page.request.post(`${base}/sources`, {
        data: {
          kind: "url",
          title: baselineTitle,
          url: `http://127.0.0.1:${feedPort}/baseline`,
        },
      });
      expect(createdRes.ok()).toBe(true);
      const baselineSource: Source = (await createdRes.json()).source;
      await expect
        .poll(
          async () =>
            (await sources(page)).find((s) => s.id === baselineSource.id)
              ?.status,
          { timeout: 30000 },
        )
        .toBe("ready");

      await page.goto(`/n/${nb}/learn`);
      await expect(
        page.getByRole("heading", { name: "Overview", exact: true }),
      ).toBeVisible();

      await page
        .locator(`.learn-tabs a[href="/n/${nb}/learn/watches"]`)
        .click();
      await page
        .getByRole("button", { name: "Add watch", exact: true })
        .click();
      await page.getByLabel("Name", { exact: true }).fill("Taipei shade feed");
      await page
        .getByLabel("URL", { exact: true })
        .fill(`http://127.0.0.1:${feedPort}/feed.xml`);
      await page
        .getByRole("button", { name: "Save watch", exact: true })
        .click();
      await expect(
        page.getByText("Taipei shade feed", { exact: true }),
      ).toBeVisible();

      await page.locator(`.learn-tabs a[href="/n/${nb}/learn"]`).click();
      await page
        .getByRole("button", { name: "Run learning", exact: true })
        .click();

      await expect
        .poll(
          async () => {
            const st = await (
              await page.request.get(`${base}/learn/status`)
            ).json();
            const run = st.runs?.items?.[0];
            if (!run || run.state !== "completed" || !run.digest_source_id)
              return "waiting";
            const d = await (
              await page.request.get(
                `${base}/learn/digests/${run.digest_source_id}`,
              )
            ).json();
            return d.status === "ready" && d.text ? "ready" : "digest-pending";
          },
          { timeout: 45000 },
        )
        .toBe("ready");

      await page.locator(`.learn-tabs a[href="/n/${nb}/learn/inbox"]`).click();
      const item = page
        .locator(".learn-item")
        .filter({ hasText: candidateTitle });
      await expect(item).toBeVisible();
      await item.getByRole("button", { name: "Accept", exact: true }).click();

      await page
        .getByRole("link", { name: "Conversation", exact: true })
        .click();
      const row = page
        .locator(".source-row")
        .filter({ hasText: candidateTitle });
      await expect(row).toBeVisible();
      await expect(row).toHaveAttribute("data-status", "ready", {
        timeout: 30000,
      });

      await page.getByRole("link", { name: "Learning", exact: true }).click();
      const readDigest = page.getByRole("button", {
        name: "Read digest",
        exact: true,
      });
      await expect(readDigest).toBeVisible();
      await readDigest.click();

      const digestLink = page
        .getByRole("dialog")
        .getByRole("link", { name: baselineTitle });
      await expect(digestLink).toBeVisible();
      await expect(digestLink).toHaveAttribute(
        "href",
        new RegExp(
          `^/n/${nb}/passage\\?source=${baselineSource.id}&version=1&`,
        ),
      );
      const historicalLink = await digestLink.getAttribute("href");
      expect(historicalLink).toBeTruthy();
      await digestLink.click();

      await expect(page).toHaveURL(
        new RegExp(`/n/${nb}#source=${baselineSource.id}`),
      );
      await expect
        .poll(async () =>
          (await page.getByTestId("citation-highlight").allTextContents()).join(
            "",
          ),
        )
        .toContain(baselineText);

      const policy = await page.request.put(`${base}/learn/settings`, {
        data: {
          enabled: true,
          language: "en",
          guides: false,
          gaps: false,
          overview: false,
          quality: false,
          notifications: false,
        },
      });
      expect(policy.ok()).toBe(true);
      const advance = (phase: "refresh" | "retention") =>
        execFileSync(
          "uv",
          [
            "--directory",
            "../server",
            "run",
            "python",
            "tests/learn/live_retention_fixture.py",
            nb,
            baselineSource.id,
            phase,
          ],
          { timeout: 30000, stdio: ["ignore", "pipe", "pipe"] },
        );
      baselineRevision = 2;
      advance("refresh");
      await expect
        .poll(
          async () => {
            const s = (await sources(page)).find(
              (s) => s.id === baselineSource.id,
            );
            return s?.status === "ready" ? s.current_version : null;
          },
          { timeout: 30000 },
        )
        .toBe(2);
      expect(
        (await sources(page)).find((s) => s.id === baselineSource.id)?.title,
      ).toBe(baselineTitle);
      const oldPassages = await page.request.get(
        `${base}/sources/${baselineSource.id}/chunks?version=1`,
      );
      expect((await oldPassages.json()).items).toEqual([]);
      advance("retention");
      await expect
        .poll(
          async () =>
            (
              await page.request.get(
                `${base}/sources/${baselineSource.id}/raw?version=1`,
              )
            ).status(),
          { timeout: 30000 },
        )
        .toBe(410);
      expect(
        (
          await page.request.get(`${base}/sources/${baselineSource.id}/raw`)
        ).status(),
      ).toBe(200);
      // Follow the saved digest address after the old index and original bytes are gone.
      await page.goto(historicalLink!);
      await expect
        .poll(async () =>
          (await page.getByTestId("citation-highlight").allTextContents()).join(
            "",
          ),
        )
        .toContain(baselineText);
      await expect(page.getByTestId("citation-highlight")).not.toContainText(
        "Updated route",
      );
    } finally {
      try {
        // A ready refreshed source does not imply its learning run has finished
        // writing the digest. Drain that run before removing this test's artifacts.
        await page.request.put(`${base}/learn/settings`, {
          data: { ...initialPolicy, enabled: false },
        });
        await expect
          .poll(async () => {
            const status = await (
              await page.request.get(`${base}/learn/status`)
            ).json();
            return status.runs.items.every(
              (run: { state: string }) => run.state !== "running",
            );
          })
          .toBe(true);
        const watchesRes = await page.request.get(`${base}/watches`);
        if (watchesRes.ok()) {
          const watchesData = await watchesRes.json();
          for (const w of watchesData.items ?? []) {
            await page.request.delete(`${base}/watches/${w.id}`);
          }
        }
        for (const s of await sources(page)) {
          if (!initialIds.has(s.id)) {
            await page.request.delete(`${base}/sources/${s.id}?purge=true`);
          }
        }
        await page.request.put(`${base}/learn/settings`, {
          data: initialPolicy,
        });
      } finally {
        await new Promise<void>((resolve) => server.close(() => resolve()));
      }
    }
  });
});
