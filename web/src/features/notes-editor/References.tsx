import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import { ErrorState, Loading, sourceTitle, errorText } from "../../components/ui";
import { notesAPI } from "./api";
// The references request rejects a body of more than 500 URLs.
const REFERENCE_LIMIT = 500;
async function loadReferences(
  nb: string,
  urls: string[],
  signal?: AbortSignal,
) {
  const unique = [...new Set(urls)];
  const items: Awaited<ReturnType<typeof notesAPI.references>>["items"] = [];
  for (let start = 0; start < unique.length; start += REFERENCE_LIMIT) {
    if (signal?.aborted) break;
    const page = await notesAPI.references(
      nb,
      unique.slice(start, start + REFERENCE_LIMIT),
      signal,
    );
    if (signal?.aborted) break;
    items.push(...page.items);
  }
  return { items };
}
export function References({
  nb,
  urls,
  onOpen,
}: {
  nb: string;
  urls: string[];
  onOpen: (url: string) => void;
}) {
  const { t } = useI18n();
  const query = useQuery({
    queryKey: ["note-references", nb, urls],
    queryFn: ({ signal }) => loadReferences(nb, urls, signal),
    enabled: urls.length > 0,
  });
  if (!urls.length)
    return <p className="caption muted">{t("editor.noCitations")}</p>;
  if (query.isPending) return <Loading />;
  if (query.error)
    return <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />;
  const unique = query.data.items.filter(
    (item, index, all) =>
      all.findIndex((other) => other.source_id === item.source_id) === index,
  );
  return unique.map((item) => (
    <button
      key={item.source_id}
      className="plain"
      onClick={() => onOpen(item.url)}
    >
      {item.available ? sourceTitle(item, t) : t("editor.unavailable")}
    </button>
  ));
}
