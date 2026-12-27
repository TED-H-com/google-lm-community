import { request } from "../../api/client";

export type CheckStatus = "ok" | "warning" | "failure";

export interface DoctorCheck {
  id: string;
  status: CheckStatus;
  notebook: string | null;
  message: Record<"en" | "zh-Hant", string>;
  action: Record<"en" | "zh-Hant", string> | null;
  metrics: Record<string, unknown>;
}

export interface DoctorVersion {
  version: string;
  commit: string;
  built_at: string | null;
  web_built_at?: string | null;
  web_commit?: string | null;
}

export interface DoctorReport {
  version: DoctorVersion;
  checked_at: string;
  duration_ms: number;
  checks: DoctorCheck[];
  ok: boolean;
}

export const systemAPI = {
  doctor: (notebook?: string) =>
    request<DoctorReport>(
      `/system/doctor${notebook ? `?notebook=${encodeURIComponent(notebook)}` : ""}`,
    ),
};
