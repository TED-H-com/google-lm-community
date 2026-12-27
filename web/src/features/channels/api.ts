import { request, json, nbPath } from "../../api/client";
export type Role = "reader" | "writer";
export interface Account {
  name: string;
  channel: "telegram" | "line" | "discord" | "webhook";
  mode: string;
  healthy: boolean | null;
  bot_name: string;
  detail?: string | null;
}
export interface Binding {
  id: string;
  account: string;
  channel: Account["channel"];
  chat_id: string;
  chat_title: string;
  role: Role;
  language: string;
  last_activity: string | null;
  deliverable: boolean;
}
export interface PairCode {
  code: string;
  message: string;
  expires_at: string;
}
const base = (nb: string) => `${nbPath(nb)}/channels`;
export const channelAPI = {
  accounts: (check = false) =>
    request<{ items: Account[]; next_cursor: null }>(
      `/channels/accounts?check=${check}`,
    ),
  bindings: (nb: string) =>
    request<{ items: Binding[]; next_cursor: null }>(base(nb)),
  pair: (nb: string, account: string, role: Role) =>
    request<PairCode>(`${base(nb)}/pair`, json({ account, role })),
  bind: (nb: string, account: string, chat: string, role: Role) =>
    request<Binding>(`${base(nb)}/bind`, json({ account, chat, role })),
  role: (nb: string, id: string, role: Role) =>
    request<Binding>(`${base(nb)}/${id}`, json({ role }, "PATCH")),
  unbind: (nb: string, id: string) =>
    request<void>(`${base(nb)}/${id}`, { method: "DELETE" }),
  test: (nb: string, id: string) =>
    request<{ id: string; state: string }>(`${base(nb)}/${id}/test`, json({})),
};
