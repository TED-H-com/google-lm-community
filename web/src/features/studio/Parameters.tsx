import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { APIError } from "../../api/client";
import { useI18n } from "../../app/i18n";
import { ErrorState, Loading, Modal, errorText } from "../../components/ui";
import { studioAPI, type Artifact, type KindId, type Parameters } from "./api";
export function ParametersSheet({
  nb,
  kind,
  previous,
  onClose,
  onCreated,
}: {
  nb: string;
  kind: KindId;
  previous?: Artifact;
  onClose: () => void;
  onCreated: (a: Artifact) => void;
}) {
  const { t, language } = useI18n();
  const [title, setTitle] = useState(previous?.title ?? "");
  const [lang, setLang] = useState(previous?.language ?? language);
  const [params, setParams] = useState<Parameters>(() => {
    if (!previous?.parameters)
      return {
        length: "standard",
        focus: "",
        hosts: [{ name: "Alex" }, { name: "Jamie" }],
      };
    return {
      source_ids: previous.parameters.source_ids,
      length: previous.parameters.length ?? "standard",
      focus: previous.parameters.focus ?? "",
      audience: previous.parameters.audience ?? "",
      model: previous.parameters.model ?? null,
      instruction: previous.parameters.instruction ?? "",
      template_id: previous.parameters.template_id ?? null,
      things: previous.parameters.things ?? [],
      dimensions: previous.parameters.dimensions ?? [],
      fields: previous.parameters.fields ?? [],
      speech_profile: previous.parameters.speech_profile ?? null,
      hosts: previous.parameters.hosts ?? [{ name: "Alex" }, { name: "Jamie" }],
      tone: previous.parameters.tone,
      pronunciation: previous.parameters.pronunciation ?? {},
    };
  });
  const [things, setThings] = useState(
    previous?.parameters.things?.join(", ") ?? "",
  );
  const [dimensions, setDimensions] = useState(
    previous?.parameters.dimensions?.join(", ") ?? "",
  );
  const [fields, setFields] = useState(
    previous?.parameters.fields?.join("\n") ?? "",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const [saved, setSaved] = useState(false);
  const sources = useQuery({
    queryKey: ["studio-sources", nb],
    queryFn: () => studioAPI.sources(nb),
  });
  const templates = useQuery({
    queryKey: ["studio-templates", nb],
    queryFn: () => studioAPI.templates(nb),
    enabled: kind === "custom",
  });
  const columns = params.fields ?? [];
  const validFields =
    kind !== "extraction" ||
    (columns.length > 0 &&
      columns.length <= 12 &&
      new Set(columns).size === columns.length &&
      columns.every((field) => field.trim() && [...field].length <= 80));
  const estimate = useQuery({
    queryKey: ["studio-estimate", nb, kind, lang, title, params],
    queryFn: () =>
      studioAPI.estimate(nb, {
        kind,
        title: title || t(`studio.kind.${kind}`),
        language: lang,
        parameters: params,
      }),
    enabled: (params.source_ids?.length ?? 1) > 0 && validFields,
  });
  const change = (next: Partial<Parameters>) =>
    setParams((p) => ({ ...p, ...next }));
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!validFields) return;
    setBusy(true);
    setError(undefined);
    try {
      onCreated(
        await studioAPI.make(
          nb,
          {
            kind,
            title: title || t(`studio.kind.${kind}`),
            language: lang,
            parameters: params,
          },
          previous?.id,
        ),
      );
    } catch (e) {
      if (!(e instanceof APIError && e.status === 401)) setError(e);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      title={t(`studio.kind.${kind}`)}
      description={t("studio.parametersHelp")}
      open
      onOpenChange={(v) => {
        if (!v && !busy) onClose();
      }}
    >
      <form className="studio-form" onSubmit={(e) => void submit(e)}>
        <label>
          {t("studio.name")}
          <input
            value={title}
            maxLength={400}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={t(`studio.kind.${kind}`)}
          />
        </label>
        <div className="studio-form-pair">
          <label>
            {t("studio.language")}
            <select
              value={lang}
              onChange={(e) => setLang(e.target.value as "en" | "zh-Hant")}
            >
              <option value="en">{t("studio.english")}</option>
              <option value="zh-Hant">{t("studio.chinese")}</option>
            </select>
          </label>
          <label>
            {t("studio.length")}
            <select
              value={params.length ?? "standard"}
              onChange={(e) =>
                change({ length: e.target.value as Parameters["length"] })
              }
            >
              {["short", "standard", "long"].map((l) => (
                <option value={l} key={l}>
                  {t(`studio.length.${l}`)}
                </option>
              ))}
            </select>
          </label>
        </div>
        <label>
          {t("studio.focus")}
          <textarea
            rows={2}
            value={params.focus ?? ""}
            maxLength={4000}
            onChange={(e) => change({ focus: e.target.value })}
          />
        </label>
        <details>
          <summary>
            {t("studio.sourceSelection", {
              count: params.source_ids?.length ?? sources.data?.length ?? 0,
            })}
          </summary>
          {sources.isPending ? (
            <Loading />
          ) : sources.error ? (
            <ErrorState
              error={errorText(sources.error, t)}
              retry={() => void sources.refetch()}
            />
          ) : (
            <div className="studio-source-options">
              <label className="studio-check">
                <input
                  type="checkbox"
                  checked={params.source_ids == null}
                  onChange={(e) =>
                    change({ source_ids: e.target.checked ? null : [] })
                  }
                />
                {t("studio.allSources")}
              </label>
              {sources.data?.map((source) => (
                <label className="studio-check" key={source.id}>
                  <input
                    type="checkbox"
                    checked={
                      params.source_ids == null ||
                      params.source_ids.includes(source.id)
                    }
                    onChange={(e) => {
                      const ids =
                        params.source_ids ?? sources.data!.map((s) => s.id);
                      change({
                        source_ids: e.target.checked
                          ? [...ids, source.id]
                          : ids.filter((id) => id !== source.id),
                      });
                    }}
                  />
                  {source.title}
                </label>
              ))}
            </div>
          )}
        </details>
        {kind === "custom" && (
          <>
            <label>
              {t("studio.template")}
              <select
                value={params.template_id ?? ""}
                onChange={(e) => {
                  const template = templates.data?.find(
                    (v) => v.id === e.target.value,
                  );
                  change({
                    template_id: template?.id,
                    instruction: template?.instruction ?? "",
                  });
                }}
              >
                <option value="">{t("studio.newInstruction")}</option>
                {templates.data?.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.title}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {t("studio.instruction")}
              <textarea
                required
                maxLength={8000}
                value={params.instruction ?? ""}
                onChange={(e) =>
                  change({
                    instruction: e.target.value,
                    template_id: undefined,
                  })
                }
              />
            </label>
            <button
              type="button"
              disabled={!params.instruction || busy || saved}
              onClick={async () => {
                setBusy(true);
                try {
                  await studioAPI.saveTemplate(
                    nb,
                    title || t("studio.kind.custom"),
                    params.instruction!,
                  );
                  setSaved(true);
                  await templates.refetch();
                } catch (e) {
                  if (!(e instanceof APIError && e.status === 401)) setError(e);
                } finally {
                  setBusy(false);
                }
              }}
            >
              {t(saved ? "studio.templateSaved" : "studio.saveTemplate")}
            </button>
          </>
        )}
        {kind === "extraction" && (
          <label>
            {t("studio.fields")}
            <textarea
              required
              rows={4}
              aria-invalid={!!fields && !validFields}
              aria-describedby="studio-fields-help"
              value={fields}
              onChange={(e) => {
                setFields(e.target.value);
                change({
                  fields: e.target.value
                    .split("\n")
                    .map((v) => v.trim())
                    .filter(Boolean),
                });
              }}
            />
            <span
              id="studio-fields-help"
              className={
                fields && !validFields ? "caption text-danger" : "caption muted"
              }
              aria-live="polite"
            >
              {fields && !validFields && `${t("common.error")} · `}
              {t("studio.fieldsHelp")}
            </span>
          </label>
        )}
        {kind === "comparison" && (
          <>
            <label>
              {t("studio.things")}
              <input
                value={things}
                onChange={(e) => {
                  setThings(e.target.value);
                  change({
                    things: e.target.value
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean),
                  });
                }}
              />
            </label>
            <label>
              {t("studio.dimensions")}
              <input
                value={dimensions}
                onChange={(e) => {
                  setDimensions(e.target.value);
                  change({
                    dimensions: e.target.value
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean),
                  });
                }}
              />
            </label>
          </>
        )}
        {kind === "audio_overview" && (
          <>
            <div className="studio-form-pair">
              {[0, 1].map((index) => (
                <label key={index}>
                  {t(index === 0 ? "studio.explainer" : "studio.questioner")}
                  <input
                    required
                    maxLength={60}
                    value={params.hosts?.[index].name ?? ""}
                    onChange={(e) =>
                      change({
                        hosts: params.hosts!.map((h, i) =>
                          i === index ? { ...h, name: e.target.value } : h,
                        ),
                      })
                    }
                  />
                </label>
              ))}
            </div>
            <label>
              {t("studio.tone")}
              <input
                value={params.tone ?? ""}
                maxLength={200}
                onChange={(e) => change({ tone: e.target.value })}
              />
            </label>
            <label>
              {t("studio.speechProfile")}
              <input
                value={params.speech_profile ?? ""}
                onChange={(e) =>
                  change({ speech_profile: e.target.value || null })
                }
              />
            </label>
            <p className="caption muted">{t("studio.scriptFallback")}</p>
            <details>
              <summary>{t("studio.voices")}</summary>
              <div className="studio-form-pair">
                {[0, 1].map((index) => (
                  <label key={index}>
                    {t("studio.voice", { number: index + 1 })}
                    <input
                      value={params.hosts?.[index].voice ?? ""}
                      onChange={(e) =>
                        change({
                          hosts: params.hosts!.map((h, i) =>
                            i === index
                              ? { ...h, voice: e.target.value || null }
                              : h,
                          ),
                        })
                      }
                    />
                  </label>
                ))}
              </div>
              <label>
                {t("studio.pronunciation")}
                <textarea
                  defaultValue={Object.entries(params.pronunciation ?? {})
                    .map(([a, b]) => `${a}=${b}`)
                    .join("\n")}
                  onChange={(e) =>
                    change({
                      pronunciation: Object.fromEntries(
                        e.target.value
                          .split("\n")
                          .filter((s) => s.includes("="))
                          .map((s) => {
                            const index = s.indexOf("=");
                            return [s.slice(0, index), s.slice(index + 1)];
                          }),
                      ),
                    })
                  }
                />
              </label>
            </details>
          </>
        )}
        <details>
          <summary>{t("studio.moreOptions")}</summary>
          <label>
            {t("studio.audience")}
            <input
              value={params.audience ?? ""}
              maxLength={1000}
              onChange={(e) => change({ audience: e.target.value })}
            />
          </label>
          <label>
            {t("studio.model")}
            <input
              value={params.model ?? ""}
              onChange={(e) => change({ model: e.target.value || null })}
            />
          </label>
        </details>
        {estimate.data && estimate.data.source_count > 0 && (
          <div className="caption muted" data-testid="studio-cost-estimate">
            <p>
              {t("studio.costEstimate", {
                calls: estimate.data.estimated_calls,
                inTokens: estimate.data.estimated_input_tokens,
                outTokens: estimate.data.estimated_output_tokens,
              })}
            </p>
            {estimate.data.estimated_speech_minutes > 0 && (
              <p>
                {t("studio.speechEstimate", {
                  minutes: estimate.data.estimated_speech_minutes,
                  chars: estimate.data.estimated_speech_characters,
                })}
              </p>
            )}
            {!estimate.data.within_budget && (
              <p className="text-danger">
                {t("studio.budgetExceeded", {
                  total: estimate.data.estimated_total_tokens,
                  budget: estimate.data.total_budget,
                })}
              </p>
            )}
          </div>
        )}
        {!sources.isPending && !sources.error && !sources.data?.length && (
          <p className="muted">{t("studio.noSources")}</p>
        )}
        {error != null && <ErrorState error={errorText(error, t)} />}
        <div className="dialog-actions">
          <button type="button" disabled={busy} onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            className="primary"
            disabled={
              busy ||
              !validFields ||
              params.source_ids?.length === 0 ||
              sources.isPending ||
              !!sources.error ||
              !sources.data?.length ||
              estimate.data?.within_budget === false
            }
          >
            {t(busy ? "common.working" : "studio.generate")}
          </button>
        </div>
      </form>
    </Modal>
  );
}
