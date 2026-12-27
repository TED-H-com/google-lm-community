import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { PageProps } from "../../app/features";
import { useI18n } from "../../app/i18n";
import { APIError } from "../../api/client";
import {
  Confirm,
  Empty,
  ErrorState,
  Loading,
  Modal,
  errorText,
} from "../../components/ui";
import { toast } from "../../components/toasts";
import { usePermissions } from "../shell/api";
import { channelAPI, type PairCode, type Role } from "./api";
import "./channels.css";

export interface ChannelsDraft {
  mode?: "pair" | "bind" | null;
  account?: string;
  role?: Role;
  chat?: string;
}

export const channelsDraftKey = (nb: string) =>
  ["channels-draft", nb] as const;

export function Channels({ nb }: PageProps) {
  const { t, language } = useI18n();
  const { isOwner } = usePermissions();
  const client = useQueryClient();
  const initialDraft = client.getQueryData<ChannelsDraft>(channelsDraftKey(nb));
  const accounts = useQuery({
    queryKey: ["channel-accounts"],
    queryFn: () => channelAPI.accounts(),
    enabled: isOwner,
    retry: false,
  });
  const denied =
    !isOwner ||
    (accounts.error instanceof APIError &&
      [401, 403].includes(accounts.error.status));
  const bindings = useQuery({
    queryKey: ["channel-bindings", nb],
    queryFn: () => channelAPI.bindings(nb),
    enabled: isOwner && !denied && !accounts.isPending && !accounts.error,
    retry: false,
    refetchInterval: 10000,
  });
  const [mode, setMode] = useState<"pair" | "bind" | null>(
    () => initialDraft?.mode ?? null,
  );
  const [account, setAccount] = useState(() => initialDraft?.account ?? "");
  const [role, setRole] = useState<Role>(() => initialDraft?.role ?? "reader");
  const [chat, setChat] = useState(() => initialDraft?.chat ?? "");
  const [code, setCode] = useState<PairCode | null>(null);
  const [busy, setBusy] = useState("");
  const [checking, setChecking] = useState(false);
  useEffect(() => {
    client.setQueryData<ChannelsDraft>(channelsDraftKey(nb), {
      mode,
      account,
      role,
      chat,
    });
  }, [client, nb, mode, account, role, chat]);
  const selected = account || accounts.data?.items[0]?.name || "";
  const refresh = () =>
    client.invalidateQueries({ queryKey: ["channel-bindings", nb] });
  const act = async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key);
    try {
      await fn();
      await refresh();
    } catch (error) {
      toast.error(errorText(error, t));
    } finally {
      setBusy("");
    }
  };
  const date = (value: string) =>
    new Intl.DateTimeFormat(language, {
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date(value));
  return (
    <section
      className="settings-section channels-section"
      aria-labelledby="channels-heading"
    >
      <div className="section-heading">
        <h2 id="channels-heading">{t("channels.title")}</h2>
        <button
          disabled={!accounts.data?.items.length || denied}
          onClick={() => {
            setMode("pair");
            setCode(null);
          }}
        >
          {t("channels.createPair")}
        </button>
      </div>
      <p className="muted channels-intro">{t("channels.description")}</p>
      {denied ? (
        <Empty title={t("channels.ownerOnly")} />
      ) : accounts.isPending ? (
        <Loading />
      ) : accounts.error ? (
        <ErrorState
          error={errorText(accounts.error, t)}
          retry={() => void accounts.refetch()}
        />
      ) : !accounts.data.items.length ? (
        <Empty
          title={t("channels.noAccounts")}
          detail={t("channels.configure")}
        />
      ) : (
        <>
          <div className="channels-subheading">
            <h3>{t("channels.accounts")}</h3>
            <button
              disabled={checking}
              onClick={async () => {
                setChecking(true);
                try {
                  client.setQueryData(
                    ["channel-accounts"],
                    await channelAPI.accounts(true),
                  );
                } catch (error) {
                  toast.error(errorText(error, t));
                } finally {
                  setChecking(false);
                }
              }}
            >
              {t(checking ? "common.working" : "channels.check")}
            </button>
          </div>
          <ul className="channels-accounts">
            {accounts.data.items.map((item) => (
              <li key={item.name}>
                <div>
                  <strong>{item.name}</strong>
                  <span className="caption muted">
                    {t(`channels.platform.${item.channel}`)}
                  </span>
                </div>
                <span
                  className={`caption ${item.healthy === false ? "text-danger" : "muted"}`}
                >
                  {item.healthy === false && item.detail
                    ? `${t("channels.unhealthy")}: ${item.detail}`
                    : t(
                        item.healthy === null
                          ? "channels.unchecked"
                          : item.healthy
                            ? "channels.healthy"
                            : "channels.unhealthy",
                      )}
                </span>
              </li>
            ))}
          </ul>
          <div className="channels-subheading">
            <h3>{t("channels.bindings")}</h3>
            <button
              onClick={() => {
                setMode("bind");
                setCode(null);
              }}
            >
              {t("channels.bind")}
            </button>
          </div>
          {bindings.isPending ? (
            <Loading />
          ) : bindings.error ? (
            <ErrorState
              error={errorText(bindings.error, t)}
              retry={() => void bindings.refetch()}
            />
          ) : !bindings.data.items.length ? (
            <Empty
              title={t("channels.empty")}
              detail={t("channels.emptyHelp")}
            />
          ) : (
            <div
              className="channels-table"
              role="table"
              aria-label={t("channels.bindings")}
            >
              <div className="channels-row channels-column-headings" role="row">
                <span role="columnheader">{t("channels.chat")}</span>
                <span role="columnheader">{t("channels.role")}</span>
                <span role="columnheader">{t("channels.delivery")}</span>
                <span role="columnheader">{t("channels.actions")}</span>
              </div>
              {bindings.data.items.map((binding) => (
                <div className="channels-row" role="row" key={binding.id}>
                  <div role="cell" className="channels-chat">
                    <strong>{binding.chat_title || binding.chat_id}</strong>
                    <span className="caption muted">
                      {binding.account} · {binding.chat_id}
                    </span>
                    <span className="caption muted">
                      {binding.last_activity
                        ? t("channels.lastActive", {
                            date: date(binding.last_activity),
                          })
                        : t("channels.noActivity")}
                    </span>
                  </div>
                  <div role="cell">
                    <select
                      aria-label={t("channels.roleFor", {
                        chat: binding.chat_title || binding.chat_id,
                      })}
                      value={binding.role}
                      disabled={!!busy}
                      onChange={(e) =>
                        void act(binding.id, () =>
                          channelAPI.role(
                            nb,
                            binding.id,
                            e.target.value as Role,
                          ),
                        )
                      }
                    >
                      <option value="reader">{t("channels.reader")}</option>
                      <option value="writer">{t("channels.writer")}</option>
                    </select>
                  </div>
                  <div role="cell">
                    <span
                      className={`caption ${binding.deliverable ? "muted" : "text-danger"}`}
                    >
                      {t(
                        binding.deliverable
                          ? "channels.deliverable"
                          : "channels.blocked",
                      )}
                    </span>
                  </div>
                  <div role="cell" className="channels-row-actions">
                    <button
                      disabled={!!busy}
                      onClick={() =>
                        void act(binding.id, async () => {
                          await channelAPI.test(nb, binding.id);
                          toast.success(t("channels.testQueued"));
                        })
                      }
                    >
                      {t("channels.test")}
                    </button>
                    <Confirm
                      title={t("channels.unbind")}
                      description={t("channels.unbindHelp", {
                        chat: binding.chat_title || binding.chat_id,
                      })}
                      onConfirm={async () => {
                        await channelAPI.unbind(nb, binding.id);
                        await refresh();
                      }}
                    >
                      <button disabled={!!busy}>{t("channels.unbind")}</button>
                    </Confirm>
                  </div>
                </div>
              ))}
            </div>
          )}
          <p className="caption muted channels-footnote">
            {t("channels.rolesHelp")}
          </p>
        </>
      )}
      <Modal
        title={t(mode === "bind" ? "channels.bind" : "channels.createPair")}
        description={t(code ? "channels.sendExact" : "channels.pairHelp")}
        open={mode !== null}
        onOpenChange={(open) => {
          if (!open && !busy) {
            setMode(null);
            setCode(null);
          }
        }}
      >
        {code ? (
          <div className="form">
            <p>
              {t("channels.account")}: <strong>{selected}</strong>
            </p>
            <pre className="channels-code">{code.message}</pre>
            <p className="caption muted">
              {t("channels.expires", { date: date(code.expires_at) })}
            </p>
            <div>
              <button
                className="primary"
                onClick={() =>
                  void navigator.clipboard
                    .writeText(code.message)
                    .then(() => toast.success(t("common.copied")))
                    .catch((error) => toast.error(errorText(error, t)))
                }
              >
                {t("channels.copyMessage")}
              </button>
            </div>
          </div>
        ) : (
          <form
            className="form"
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy("form");
              try {
                if (mode === "pair")
                  setCode(await channelAPI.pair(nb, selected, role));
                else {
                  await channelAPI.bind(nb, selected, chat, role);
                  setMode(null);
                  setChat("");
                  await refresh();
                }
              } catch (error) {
                if (!(error instanceof APIError && error.status === 401)) {
                  toast.error(errorText(error, t));
                }
              } finally {
                setBusy("");
              }
            }}
          >
            <label>
              {t("channels.account")}
              <select
                value={selected}
                onChange={(e) => setAccount(e.target.value)}
              >
                {accounts.data?.items.map((item) => (
                  <option key={item.name} value={item.name}>
                    {item.name} · {t(`channels.platform.${item.channel}`)}
                  </option>
                ))}
              </select>
            </label>
            {mode === "bind" && (
              <label>
                {t("channels.chatId")}
                <input
                  required
                  maxLength={100}
                  value={chat}
                  onChange={(e) => setChat(e.target.value)}
                />
              </label>
            )}
            <label>
              {t("channels.role")}
              <select
                value={role}
                onChange={(e) => setRole(e.target.value as Role)}
              >
                <option value="reader">{t("channels.reader")}</option>
                <option value="writer">{t("channels.writer")}</option>
              </select>
            </label>
            <p className="caption muted">{t("channels.rolesHelp")}</p>
            <div className="dialog-actions">
              <button className="primary" disabled={!!busy || !selected}>
                {t(
                  busy
                    ? "common.working"
                    : mode === "bind"
                      ? "channels.bind"
                      : "channels.createPair",
                )}
              </button>
            </div>
          </form>
        )}
      </Modal>
    </section>
  );
}
