import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "../../components/toasts";
import { useI18n } from "../../app/i18n";
import { settingsSections, type PageProps } from "../../app/features";
import { notebookAPI } from "../notebooks/api";
import { chatAPI } from "../chat/api";
import { usePermissions } from "../shell/api";
import { tokenAPI } from "./api";
import { Storage } from "./Storage";
import {
  Loading,
  ErrorState,
  Empty,
  Modal,
  Confirm,
  errorText,
} from "../../components/ui";
import { notebookModel, notebookModels } from "../../api/notebook-models";
import type { Notebook } from "../../api/types";
export function Settings({ nb }: PageProps) {
  const { t } = useI18n();
  const { isOwner } = usePermissions();
  const notebook = useQuery({
    queryKey: ["notebook", nb],
    queryFn: () => notebookAPI.get(nb),
    retry: false,
    refetchOnMount: false,
  });
  const ready = !!notebook.data;
  const stats = useQuery({
    queryKey: ["stats", nb],
    queryFn: () => notebookAPI.stats(nb),
    enabled: ready,
  });
  return (
    <div className="page settings-page">
      <div className="page-heading">
        <h1>{t("settings.title")}</h1>
      </div>
      {notebook.isPending ? (
        <Loading />
      ) : notebook.error ? (
        <ErrorState
          error={errorText(notebook.error, t)}
          retry={() => void notebook.refetch()}
        />
      ) : (
        <General key={nb} nb={nb} notebook={notebook.data} />
      )}
      {ready && (
        <>
          <section className="settings-section">
            <h2>{t("settings.storage")}</h2>
            {stats.isPending ? (
              <Loading />
            ) : stats.error ? (
              <ErrorState
                error={errorText(stats.error, t)}
                retry={() => void stats.refetch()}
              />
            ) : (
              <Storage stats={stats.data} />
            )}
          </section>
          <Tokens nb={nb} />
        </>
      )}
      {settingsSections
        .filter(
          (section) =>
            ready ||
            (!notebook.isPending &&
              isOwner &&
              (section.id === "archive" || section.id === "system")),
        )
        .map((section) => (
          <section.component key={section.id} nb={nb} />
        ))}
    </div>
  );
}
function General({ nb, notebook }: { nb: string; notebook: Notebook }) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const client = useQueryClient();
  const [title, setTitle] = useState(notebook.title);
  const [description, setDescription] = useState(notebook.description ?? "");
  const [icon, setIcon] = useState(notebook.icon ?? "");
  const [chat, setChat] = useState(notebookModel(notebook, "chat") ?? "");
  const [fast, setFast] = useState(notebookModel(notebook, "fast") ?? "");
  const [busy, setBusy] = useState(false);
  const models = useQuery({
    queryKey: ["models", nb],
    queryFn: () => chatAPI.notebookModels(nb),
  });
  return (
    <section className="settings-section">
      <h2>{t("settings.general")}</h2>
      {!canWrite && <p className="caption muted">{t("auth.readOnly")}</p>}
      <form
        className="form"
        onSubmit={async (e) => {
          e.preventDefault();
          if (!canWrite) return;
          setBusy(true);
          try {
            await notebookAPI.patch(nb, {
              title,
              description,
              icon,
              settings: {
                models: {
                  ...notebookModels(notebook),
                  chat: chat || models.data?.defaults.chat,
                  fast: fast || models.data?.defaults.fast,
                },
              },
            });
            await client.invalidateQueries({ queryKey: ["notebook", nb] });
            await client.invalidateQueries({ queryKey: ["notebooks"] });
            toast.success(t("common.saved"));
          } catch (e) {
            toast.error(errorText(e, t));
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="form-grid">
          <label>
            {t("common.title")}
            <input
              required
              disabled={!canWrite}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>
          <label className="icon-input">
            {t("settings.icon")}
            <input
              maxLength={64}
              disabled={!canWrite}
              value={icon}
              onChange={(e) => setIcon(e.target.value)}
            />
          </label>
        </div>
        <label>
          {t("settings.description")}
          <textarea
            rows={2}
            disabled={!canWrite}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </label>
        <h3>{t("settings.models")}</h3>
        {models.error ? (
          <ErrorState
            error={errorText(models.error, t)}
            retry={() => void models.refetch()}
          />
        ) : (
          <div className="form-grid">
            {[
              {
                label: "settings.chatModel",
                value: chat || models.data?.defaults.chat,
                set: setChat,
              },
              {
                label: "settings.fastModel",
                value: fast || models.data?.defaults.fast,
                set: setFast,
              },
            ].map((item) => (
              <label key={item.label}>
                {t(item.label)}
                <select
                  aria-label={t(item.label)}
                  disabled={!canWrite}
                  value={item.value ?? ""}
                  onChange={(e) => item.set(e.target.value)}
                >
                  <option value="" disabled>
                    {t("chat.noModels")}
                  </option>
                  {models.data?.items.map((model) => (
                    <option
                      key={model.name}
                      value={model.name}
                      disabled={!model.available}
                    >
                      {model.label} · {model.model}
                    </option>
                  ))}
                </select>
              </label>
            ))}
          </div>
        )}
        {canWrite && (
          <div>
            <button disabled={busy} className="primary">
              {t(busy ? "common.working" : "common.save")}
            </button>
          </div>
        )}
      </form>
    </section>
  );
}
function Tokens({ nb }: PageProps) {
  const { t } = useI18n();
  const { canTokens } = usePermissions();
  const client = useQueryClient();
  const tokens = useQuery({
    queryKey: ["tokens", nb],
    queryFn: () => tokenAPI.list(nb),
    enabled: canTokens,
    retry: false,
  });
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [scopes, setScopes] = useState(["read"]);
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = () => client.invalidateQueries({ queryKey: ["tokens", nb] });
  if (!canTokens) {
    return (
      <section className="settings-section">
        <div className="section-heading">
          <h2>{t("settings.tokens")}</h2>
        </div>
        <p className="caption muted">{t("auth.noTokensScope")}</p>
      </section>
    );
  }
  return (
    <section className="settings-section">
      <div className="section-heading">
        <h2>{t("settings.tokens")}</h2>
        <button onClick={() => setOpen(true)}>
          {t("settings.createToken")}
        </button>
      </div>
      {tokens.isPending ? (
        <Loading />
      ) : tokens.error ? (
        <ErrorState error={errorText(tokens.error, t)} retry={() => void tokens.refetch()} />
      ) : !tokens.data.length ? (
        <Empty title={t("settings.noTokens")} />
      ) : (
        <div className="token-list">
          {tokens.data.map((token) => (
            <div className="token-row" key={token.id}>
              <div>
                <strong>{token.name}</strong>
                <div className="caption muted">
                  {token.scopes
                    .map((s) =>
                      t(`settings.${s === "tokens" ? "tokenScope" : s}`),
                    )
                    .join(" · ")}
                </div>
              </div>
              {token.revoked_at ? (
                <span className="caption muted">{t("settings.revoked")}</span>
              ) : (
                <Confirm
                  title={t("settings.revoke")}
                  description={t("settings.revokeHelp")}
                  onConfirm={async () => {
                    await tokenAPI.revoke(nb, token.id);
                    await refresh();
                  }}
                >
                  <button>{t("settings.revoke")}</button>
                </Confirm>
              )}
            </div>
          ))}
        </div>
      )}
      <Modal
        title={t("settings.createToken")}
        open={open}
        onOpenChange={(v) => {
          if (!busy) setOpen(v);
        }}
      >
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              const result = await tokenAPI.create(nb, name, scopes);
              setSecret(result.token);
              setOpen(false);
              setName("");
              await refresh();
            } catch (e) {
              toast.error(errorText(e, t));
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            {t("settings.tokenName")}
            <input
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <fieldset>
            <legend>{t("settings.scopes")}</legend>
            {["read", "write", "jobs", "tokens"].map((scope) => (
              <label className="checkbox-label" key={scope}>
                <input
                  type="checkbox"
                  checked={scope === "read" || scopes.includes(scope)}
                  disabled={scope === "read"}
                  onChange={(e) => {
                    if (scope === "read") return;
                    setScopes(
                      e.target.checked
                        ? [...scopes, scope]
                        : scopes.filter((s) => s !== scope),
                    );
                  }}
                />
                {t(`settings.${scope === "tokens" ? "tokenScope" : scope}`)}
              </label>
            ))}
          </fieldset>
          <div className="dialog-actions">
            <button disabled={busy || !scopes.length}>
              {t(busy ? "common.working" : "settings.createToken")}
            </button>
          </div>
        </form>
      </Modal>
      <Modal
        title={t("settings.tokens")}
        description={t("settings.secret")}
        open={!!secret}
        onOpenChange={(v) => {
          if (!v) setSecret("");
        }}
      >
        <pre className="secret">{secret}</pre>
        <button
          onClick={() =>
            void navigator.clipboard
              .writeText(secret)
              .then(() => toast.success(t("common.copied")))
              .catch((e) => toast.error(errorText(e, t)))
          }
        >
          {t("common.copy")}
        </button>
      </Modal>
    </section>
  );
}
