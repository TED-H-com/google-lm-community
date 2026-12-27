import type { ComponentType } from "react";
import type { FeaturePath } from "./route-paths.generated";
import type { Citation, Message, Source } from "../api/types";
export interface PageProps {
  nb: string;
}
export interface PanelProps extends PageProps {
  openSource: (id: string, citation?: Citation) => void;
}
export interface Feature {
  id: string;
  routes?: { path: FeaturePath; component: ComponentType<PageProps> }[];
  navigation?: {
    label: string;
    path: FeaturePath;
    notebook?: boolean;
    order?: number;
  }[];
  settings?: { id: string; component: ComponentType<PageProps> }[];
  rightPanels?: {
    id: string;
    label: string;
    component: ComponentType<PanelProps>;
  }[];
  sourceViewers?: {
    id: string;
    matches: (source: Source) => boolean;
    component: ComponentType<{ nb: string; source: Source }>;
  }[];
  messageRenderers?: {
    format: string;
    component: ComponentType<{
      message: Message;
      onCitation: (citation: Citation) => void;
      notebook?: string;
      sources?: Source[];
    }>;
  }[];
  /**
   * Query-key roots (`[root, nb, ...]`) of lists this feature builds from the notebook's
   * sources. They are refreshed whenever the sources are, whoever changed them.
   */
  sourceCaches?: string[];
}
const modules = import.meta.glob<{ default: Feature }>(
  "../features/*/feature.tsx",
  { eager: true },
);
export const features = Object.values(modules)
  .map((m) => m.default)
  .sort((a, b) => a.id.localeCompare(b.id));
export const routes = features.flatMap((f) => f.routes ?? []);
export const navigation = features
  .flatMap((f) => f.navigation ?? [])
  .sort((a, b) => (a.order ?? 100) - (b.order ?? 100));
export const settingsSections = features.flatMap((f) => f.settings ?? []);
export const rightPanels = features.flatMap((f) => f.rightPanels ?? []);
export const sourceViewers = features.flatMap((f) => f.sourceViewers ?? []);
export const messageRenderers = features.flatMap(
  (f) => f.messageRenderers ?? [],
);
export const sourceCaches = features.flatMap((f) => f.sourceCaches ?? []);
