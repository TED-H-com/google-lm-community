import { useEffect, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { request, nbPath } from "../../api/client";
import type { PageProps } from "../../app/features";
import { useI18n } from "../../app/i18n";
import { Empty, Loading } from "../../components/ui";

/**
 * The one address of a cited passage:
 * `/n/{notebook}/passage?source=&version=&start=&end=[&page=]` (offsets are code points).
 * Notes, answers given to other tools and messages sent to chat applications all link here. It
 * opens the notebook with the source viewer on that range, so the passage is read in context.
 *
 * `chunk_id` is accepted for links written before passages could be rebuilt in place. A passage id
 * does not survive reprocessing, so such a link works only while that passage still exists.
 */
export interface PassageTarget {
  source: string;
  version: number;
  start: number;
  end: number;
  page?: number;
}
const whole = (value: string | null) =>
  value !== null && /^\d{1,9}$/.test(value) ? Number(value) : undefined;
export function passageTarget(search: string): PassageTarget | undefined {
  const query = new URLSearchParams(search);
  const source = query.get("source"),
    version = whole(query.get("version")),
    start = whole(query.get("start")),
    end = whole(query.get("end"));
  if (
    !source ||
    !/^[0-9A-Za-z_-]{1,40}$/.test(source) ||
    version === undefined ||
    version < 1 ||
    start === undefined ||
    end === undefined ||
    end <= start ||
    end - start > 200000
  )
    return;
  return { source, version, start, end, page: whole(query.get("page")) };
}
export interface StoredPassage {
  source_id: string;
  version: number;
  char_start: number;
  char_end: number;
  page_from: number | null;
}
/** A narrower range inside the passage is kept; anything else means the whole passage. */
export function withinPassage(
  passage: StoredPassage,
  search: string,
): PassageTarget {
  const query = new URLSearchParams(search);
  const start = whole(query.get("start")),
    end = whole(query.get("end"));
  const inside =
    start !== undefined &&
    end !== undefined &&
    start >= passage.char_start &&
    end <= passage.char_end &&
    end > start;
  return {
    source: passage.source_id,
    version: passage.version,
    start: inside ? start : passage.char_start,
    end: inside ? end : passage.char_end,
    page: passage.page_from ?? undefined,
  };
}
async function fromPassageId(
  nb: string,
  search: string,
): Promise<PassageTarget | undefined> {
  const id = new URLSearchParams(search).get("chunk_id");
  if (!id || !/^[0-9A-Za-z_-]{1,40}$/.test(id)) return;
  const found = await request<{ passages: StoredPassage[] }>(
    `${nbPath(nb)}/connect/passages/${encodeURIComponent(id)}`,
  );
  const passage = found.passages[0];
  return passage && withinPassage(passage, search);
}
export function PassageLink({ nb }: PageProps) {
  const { t } = useI18n();
  const navigate = useNavigate();
  const [missing, setMissing] = useState(false);
  useEffect(() => {
    let current = true;
    const search = window.location.search;
    const open = (target: PassageTarget | undefined) => {
      if (!current) return;
      if (!target) return setMissing(true);
      const hash = new URLSearchParams({
        source: target.source,
        version: String(target.version),
        start: String(target.start),
        end: String(target.end),
        ...(target.page ? { page: String(target.page) } : {}),
      });
      void navigate({
        to: "/n/$nb",
        params: { nb },
        hash: hash.toString(),
        replace: true,
      });
    };
    const direct = passageTarget(search);
    if (direct) open(direct);
    else fromPassageId(nb, search).then(open, () => open(undefined));
    return () => {
      current = false;
    };
  }, [nb, navigate]);
  if (!missing) return <Loading />;
  return (
    <Empty title={t("workspace.passageUnavailable")}>
      <a href={`/n/${encodeURIComponent(nb)}`}>{t("workspace.openNotebook")}</a>
    </Empty>
  );
}
