import { describe, expect, it, vi } from "vitest";
import { catalogs } from "../src/app/i18n";
import {
  fallbackName,
  filenameFrom,
  openDownload,
  readEvents,
  statusFrom,
} from "../src/features/archive/api";
import {
  errorCodes,
  errorKey,
  problemFrom,
} from "../src/features/archive/errors";
import { APIError } from "../src/api/client";

function streamOf(...parts: string[]) {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const part of parts) controller.enqueue(encoder.encode(part));
      controller.close();
    },
  });
}

describe("archive download names", () => {
  it("reads quoted, bare and extended Content-Disposition names", () => {
    expect(
      filenameFrom(
        'attachment; filename="urban-20261110T144232Z.glma"',
        "x.glma",
      ),
    ).toBe("urban-20261110T144232Z.glma");
    expect(filenameFrom("attachment; filename=a.glma", "x.glma")).toBe(
      "a.glma",
    );
    expect(
      filenameFrom(
        "attachment; filename=\"fallback.glma\"; filename*=UTF-8''%E5%9F%8E%E5%B8%82.glma",
        "x.glma",
      ),
    ).toBe("城市.glma");
  });
  it("never lets the server choose a directory", () => {
    expect(filenameFrom('attachment; filename="../../etc/passwd"', "x")).toBe(
      "passwd",
    );
    expect(filenameFrom('attachment; filename=".."', "x.glma")).toBe("x.glma");
    expect(filenameFrom(null, "x.glma")).toBe("x.glma");
  });
  it("builds a UTC fallback name like the server's", () => {
    expect(fallbackName("urban", new Date("2026-11-10T14:42:32.123Z"))).toBe(
      "urban-20261110T144232Z.glma",
    );
  });
});

describe("archive restore events", () => {
  it("frames events across split reads and CRLF, and stops when asked", async () => {
    const seen: [string, unknown][] = [];
    await readEvents(
      streamOf(
        ": keep-alive\r\n\r\nevent: status\r\nda",
        'ta: {"id":"1","state":"running"}\r\n\r\nevent: progress\ndata: {"id":"1",',
        '\ndata: "state":"running"}\n\nevent: done\ndata: {"id":"1","state":"succeeded"}\n\n',
        'event: progress\ndata: {"id":"late"}\n\n',
      ),
      (event, data) => {
        seen.push([event, data]);
        return event === "done";
      },
    );
    expect(seen.map(([e]) => e)).toEqual(["status", "progress", "done"]);
    expect(statusFrom(seen[1][1])?.state).toBe("running");
  });
  it("accepts a status event that says nothing is running", () => {
    expect(statusFrom({ restore: null })).toBeNull();
    expect(statusFrom({ restore: { id: "1", state: "failed" } })?.state).toBe(
      "failed",
    );
  });
});

describe("archive errors", () => {
  it("has a sentence in both languages for every code", () => {
    for (const code of [...errorCodes, "unknown"]) {
      const key = `archive.error.${code}`;
      expect(catalogs.en[key], key).toBeTruthy();
      expect(catalogs["zh-Hant"][key], key).toBeTruthy();
    }
    expect(errorKey("something_new")).toBe("archive.error.unknown");
  });
  it("maps bare HTTP statuses to codes", () => {
    expect(problemFrom(new APIError(401, "http_error", "")).code).toBe(
      "unauthorized",
    );
    expect(problemFrom(new APIError(413, "http_error", "")).code).toBe(
      "archive_too_large",
    );
    expect(
      problemFrom(new APIError(422, "archive_damaged", "bad member")),
    ).toEqual({ code: "archive_damaged", detail: "bad member" });
  });
});

describe("archive openDownload headers", () => {
  it("sends X-GLM-Request: 1 and encodes non-ASCII passphrases safely", async () => {
    let seenHeaders = new Headers();
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation(async (_input, init) => {
      seenHeaders = new Headers(init?.headers);
      return new Response(streamOf("GLMA\n"), {
        status: 200,
        headers: {
          "Content-Disposition": 'attachment; filename="urban-20261110T144232Z.glma"',
        },
      });
    });
    try {
      await openDownload("urban", {
        withoutCredentials: true,
        passphrase: "臺灣密碼測試1234",
      });
      expect(seenHeaders.get("X-GLM-Request")).toBe("1");
      expect(seenHeaders.get("X-Archive-Passphrase")).toBe(
        encodeURIComponent("臺灣密碼測試") + "1234",
      );
    } finally {
      spy.mockRestore();
    }
  });
});

