import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import type { PageProps } from "../../app/features";
import { Empty, ErrorState, Loading, errorText } from "../../components/ui";
import { toast } from "../../components/toasts";
import { connectAPI } from "./api";
import "./connect.css";

export function Connect({ nb }: PageProps) {
  const { t, language } = useI18n();
  const [client, setClient] = useState("claude-code");
  const [copying, setCopying] = useState(false);
  const help = useQuery({
    queryKey: ["connect", nb],
    queryFn: () => connectAPI.get(nb),
  });
  const selected =
    help.data?.recipes.find((r) => r.client === client) ??
    help.data?.recipes[0];
  return (
    <section
      id="connect"
      className="settings-section connect-section"
      aria-labelledby="connect-title"
    >
      <h2 id="connect-title">{t("connect.title")}</h2>
      <p className="muted">{t("connect.intro")}</p>
      {help.isPending ? (
        <Loading />
      ) : help.error ? (
        <ErrorState error={errorText(help.error, t)} retry={() => void help.refetch()} />
      ) : !selected ? (
        <Empty title={t("connect.empty")} />
      ) : (
        <>
          <div className="connect-toolbar">
            <label>
              {t("connect.client")}
              <select
                value={selected.client}
                onChange={(e) => setClient(e.target.value)}
              >
                {help.data.recipes.map((r) => (
                  <option key={r.client} value={r.client}>
                    {r.title[language]}
                  </option>
                ))}
              </select>
            </label>
            <button
              disabled={copying}
              onClick={async () => {
                setCopying(true);
                try {
                  await navigator.clipboard.writeText(selected.config);
                  toast.success(t("connect.copied"));
                } catch {
                  toast.error(t("connect.copyError"));
                } finally {
                  setCopying(false);
                }
              }}
            >
              {t(copying ? "connect.copying" : "connect.copy")}
            </button>
          </div>
          <p className="connect-instructions">
            {selected.instructions[language]}
          </p>
          <pre
            className="connect-code"
            tabIndex={0}
            aria-label={t("connect.configuration")}
          >
            <code>{selected.config}</code>
          </pre>
          <p className="connect-token-help muted">{t("connect.tokenHelp")}</p>
          <dl className="connect-endpoints">
            <div>
              <dt>{t("connect.mcp")}</dt>
              <dd>{help.data.mcp_url}</dd>
            </div>
            <div>
              <dt>{t("connect.openai")}</dt>
              <dd>{help.data.openai_url}</dd>
            </div>
          </dl>
        </>
      )}
    </section>
  );
}
