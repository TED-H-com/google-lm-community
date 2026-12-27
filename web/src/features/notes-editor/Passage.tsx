import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import { Loading, ErrorState, Derived, sourceTitle, errorText } from "../../components/ui";
import { notesAPI } from "./api";
import { parsePassageLink } from "./links";
import { QuoteSource } from "./QuoteSource";
export function Passage({
  nb,
  url = location.href,
}: {
  nb: string;
  url?: string;
}) {
  const { t } = useI18n();
  const target = parsePassageLink(url);
  const query = useQuery({
    queryKey: ["note-passage", url],
    queryFn: async () => {
      if (!target || target.nb !== nb || target.end - target.start > 200000)
        throw new Error(t("editor.unavailable"));
      const [source, content] = await Promise.all([
        notesAPI.source(nb, target.source),
        notesAPI.content(
          nb,
          target.source,
          target.version,
          target.start,
          target.end,
        ),
      ]);
      return { source, content };
    },
    retry: false,
  });
  if (query.isPending) return <Loading />;
  if (query.error)
    return <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />;
  return (
    <article className="note-passage-view">
      <h1>{sourceTitle(query.data.source, t)}</h1>
      <p className="caption muted">
        {t("editor.version", { number: target!.version })}
      </p>
      {query.data.source.provenance === "derived" && <Derived />}
      <blockquote>
        <mark data-testid="citation-highlight">{query.data.content.text}</mark>
      </blockquote>
      <QuoteSource
        nb={nb}
        source={query.data.source}
        passage={{ ...query.data.content, source_id: target!.source }}
      />
    </article>
  );
}
