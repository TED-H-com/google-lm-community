import { useRef, useState } from "react";
import { APIError } from "../../api/client";
import { usePermissions } from "../shell/api";
import { useI18n } from "../../app/i18n";
import type { Citation } from "../../api/types";
import { CitationChip, Markdown } from "../../components/Markdown";
import {
  Confirm,
  Derived,
  Empty,
  ErrorState,
  Modal,
  translateErrorCode,
  errorText,
} from "../../components/ui";
import { toast } from "../../components/toasts";
import { useRefreshSources } from "../sources/hooks";
import { studioAPI, type Artifact, type Unit } from "./api";

type Cite = (c: Citation) => void;
export function ArtifactViewer({
  nb,
  artifact: a,
  onCitation,
  onRefresh,
  onDelete,
  onRegenerate,
  panel = false,
}: {
  nb: string;
  artifact: Artifact;
  onCitation: Cite;
  onRefresh: () => void;
  onDelete: () => void;
  onRegenerate: () => void;
  panel?: boolean;
}) {
  const { t } = useI18n();
  const { canWrite, canTokens } = usePermissions();
  const refreshSources = useRefreshSources(nb);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const [schedule, setSchedule] = useState(false);
  const [feed, setFeed] = useState<string>();
  const [feedDialog, setFeedDialog] = useState(false);
  const [weekday, setWeekday] = useState("0");
  const [time, setTime] = useState("09:00");
  const [timezone, setTimezone] = useState(
    Intl.DateTimeFormat().resolvedOptions().timeZone,
  );
  const [changed, setChanged] = useState(true);
  const [deleteSchedule, setDeleteSchedule] = useState(false);
  const hasSchedules = Boolean(a.schedules?.length);
  const table = a.kind === "extraction" ? a.content.table : null;
  const units =
    a.kind === "extraction"
      ? []
      : (a.content.sections?.flatMap((s) => s.units) ?? []);
  const pending = ["queued", "running"].includes(a.state);
  const progress = pending ? a.progress : null;
  async function action(name: string) {
    setBusy(true);
    setError(undefined);
    try {
      await studioAPI.action(nb, a.id, name);
      if (name === "note") {
        await refreshSources();
        toast.success(t("studio.noteSaved"));
      }
      onRefresh();
    } catch (e) {
      if (!(e instanceof APIError && e.status === 401)) setError(e);
    } finally {
      setBusy(false);
    }
  }
  return (
    <article className="studio-artifact">
      <header>
        <p className="caption muted">{t(`studio.kind.${a.kind}`)}</p>
        <h3>{a.title}</h3>
        <div className="row wrap">
          <Derived />
          <span className="caption">{t(`studio.state.${a.state}`)}</span>
        </div>
      </header>
      {progress && (
        <div role="status">
          <progress
            aria-label={t("studio.progress")}
            value={progress.fraction ?? 0}
            max={1}
          />
          <p className="caption muted">
            {t("studio.generating", {
              percent: Math.round((progress.fraction ?? 0) * 100),
            })}
          </p>
        </div>
      )}
      {pending && canWrite && (
        <button disabled={busy} onClick={() => void action("cancel")}>
          {t("studio.cancel")}
        </button>
      )}
      {a.state === "cancelled" && (
        <p role="status">{t("studio.cancelledHelp")}</p>
      )}
      {a.state === "failed" && a.last_error && (
        <ErrorState
          error={
            new APIError(
              500,
              a.last_error,
              translateErrorCode(a.last_error, t) ? "" : a.last_error,
            )
          }
        />
      )}
      {canWrite && ["failed", "cancelled"].includes(a.state) && (
        <button
          className={panel ? "secondary" : "primary"}
          disabled={busy}
          onClick={() => void action("resume")}
        >
          {t("studio.resume")}
        </button>
      )}
      {a.accounting?.mapped_groups ? (
        <p className="caption muted">
          {t("studio.mapped", { count: a.accounting.source_count ?? 0 })}
        </p>
      ) : a.accounting?.source_basis === "originals" ? (
        <p className="caption muted">
          {t("studio.directOriginals", {
            count: a.accounting.source_count ?? a.citations.length,
          })}
        </p>
      ) : null}
      {!!a.accounting?.dropped_units && (
        <p className="caption muted">
          {t("studio.dropped", { count: a.accounting.dropped_units })}
        </p>
      )}
      {!!table?.length && (
        <>
          <p className="caption muted">{t("studio.extractionHelp")}</p>
          {table.some((row) => row.incomplete_fields?.length) && (
            <p role="status">{t("studio.incompleteHelp")}</p>
          )}
          <div className="table-scroll">
            <table className="studio-extraction">
              <thead>
                <tr>
                  <th>{t("workspace.sources")}</th>
                  {(a.parameters.fields ?? []).map((field) => (
                    <th key={field}>{field}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {table.map((row) => (
                  <tr key={row.source_id}>
                    <th scope="row">{row.source_title}</th>
                    {row.cells.map((cell) => (
                      <td key={cell.field}>
                        {cell.value ?? (
                          <span className="muted">
                            {t("studio.missingValue")}
                          </span>
                        )}
                        <Refs
                          refs={cell.refs}
                          citations={a.citations}
                          onCitation={onCitation}
                        />
                        {row.incomplete_fields?.includes(cell.field) && (
                          <span className="caption studio-unverified">
                            {t("studio.incomplete")}
                          </span>
                        )}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {!!units.length && (
        <>
          {[
            "flashcards",
            "quiz",
            "mind_map",
            "timeline",
            "comparison",
            "audio_overview",
          ].includes(a.kind) &&
            a.content.sections?.[0]?.source_basis && (
              <p
                className="caption muted"
                data-testid={`section-basis-${a.content.sections[0].id}`}
              >
                {a.content.sections[0].source_basis === "guides"
                  ? t("studio.sectionBasisGuides", {
                      guides: t("studio.guideUnits", {
                        count: a.content.sections[0].guide_units ?? 0,
                      }),
                      originals: t("studio.originalPassages", {
                        count: a.content.sections[0].original_passages ?? 0,
                      }),
                    })
                  : t("studio.sectionBasisOriginals", {
                      count:
                        a.content.sections[0].original_passages ??
                        a.citations.length,
                    })}
              </p>
            )}
          {a.kind === "flashcards" || a.kind === "quiz" ? (
            <StudyPlayer
              panel={panel}
              units={units}
              quiz={a.kind === "quiz"}
              citations={a.citations}
              onCitation={onCitation}
            />
          ) : a.kind === "audio_overview" ? (
            <AudioViewer nb={nb} artifact={a} onCitation={onCitation} />
          ) : a.kind === "mind_map" ? (
            <div className="studio-tree">
              {units.map((u, i) => (
                <Tree
                  key={i}
                  unit={u}
                  citations={a.citations}
                  onCitation={onCitation}
                />
              ))}
            </div>
          ) : a.kind === "timeline" ? (
            <ol className="studio-timeline">
              {units.map((u, i) => (
                <li key={i}>
                  <span className="caption muted">{u.date}</span>
                  <Claim
                    unit={u}
                    citations={a.citations}
                    onCitation={onCitation}
                  />
                </li>
              ))}
            </ol>
          ) : a.kind === "comparison" ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>{t("studio.subject")}</th>
                    <th>{t("studio.dimension")}</th>
                    <th>{t("studio.finding")}</th>
                  </tr>
                </thead>
                <tbody>
                  {units.map((u, i) => (
                    <tr key={i}>
                      <td>{u.subject}</td>
                      <td>{u.dimension}</td>
                      <td>
                        <Claim
                          unit={u}
                          citations={a.citations}
                          onCitation={onCitation}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            (a.content.sections ?? []).map((s) => (
              <section key={s.id}>
                <h4>{t(`studio.section.${s.id}`)}</h4>
                {s.source_basis && (
                  <p
                    className="caption muted"
                    data-testid={`section-basis-${s.id}`}
                  >
                    {s.source_basis === "guides"
                      ? t("studio.sectionBasisGuides", {
                          guides: t("studio.guideUnits", {
                            count: s.guide_units ?? 0,
                          }),
                          originals: t("studio.originalPassages", {
                            count: s.original_passages ?? 0,
                          }),
                        })
                      : t("studio.sectionBasisOriginals", {
                          count: s.original_passages ?? a.citations.length,
                        })}
                  </p>
                )}
                {s.units.map((u, i) => (
                  <div key={i}>
                    {u.question && <strong>{u.question}</strong>}
                    <Claim
                      unit={u}
                      citations={a.citations}
                      onCitation={onCitation}
                    />
                  </div>
                ))}
              </section>
            ))
          )}
        </>
      )}
      {!units.length && !progress && !table?.length && (
        <Empty title={t("studio.noContent")} />
      )}
      {a.state === "ready" && (
        <footer className="studio-actions">
          {canWrite && (
            <>
              <button disabled={busy} onClick={() => void action("note")}>
                {t("studio.saveNote")}
              </button>
              <button onClick={onRegenerate}>{t("studio.regenerate")}</button>
              <button onClick={() => setSchedule(true)}>
                {t("studio.schedule")}
              </button>
            </>
          )}
          <details>
            <summary>{t("studio.export")}</summary>
            <div className="row wrap">
              {[
                "markdown",
                "html",
                ...(["flashcards", "quiz"].includes(a.kind) ? ["csv"] : []),
                ...(a.kind === "extraction" ? ["csv", "json"] : []),
              ].map((format) => (
                <a
                  className="button"
                  key={format}
                  href={studioAPI.export(nb, a.id, format)}
                  download
                >
                  {t(`studio.export.${format}`)}
                </a>
              ))}
            </div>
          </details>
          {a.kind === "audio_overview" && canTokens && (
            <button
              onClick={async () => {
                setFeedDialog(true);
                setError(undefined);
                try {
                  setFeed((await studioAPI.getFeed(nb)).url);
                } catch (e) {
                  if (!(e instanceof APIError && e.status === 401)) setError(e);
                }
              }}
            >
              {t("studio.podcast")}
            </button>
          )}
        </footer>
      )}
      {!progress && canWrite && (
        <div className="row wrap">
          {hasSchedules && (
            <label className="studio-check caption">
              <input
                type="checkbox"
                checked={deleteSchedule}
                onChange={(e) => setDeleteSchedule(e.target.checked)}
              />
              {t("studio.deleteScheduleToo")}
            </label>
          )}
          <Confirm
            title={t("studio.delete")}
            description={
              hasSchedules && deleteSchedule
                ? `${t("studio.deleteHelp")} ${t("studio.deleteScheduleToo")}`
                : t("studio.deleteHelp")
            }
            onConfirm={async () => {
              await studioAPI.remove(nb, a.id, hasSchedules && deleteSchedule);
              onDelete();
            }}
          >
            <button className="plain text-danger">{t("studio.delete")}</button>
          </Confirm>
        </div>
      )}
      {error != null && <ErrorState error={errorText(error, t)} />}
      <Modal
        title={t("studio.schedule")}
        open={schedule}
        onOpenChange={setSchedule}
      >
        <form
          className="studio-form"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              await studioAPI.schedule(nb, a.id, {
                name: a.id,
                spec: { daily_at: time, timezone },
                weekday: weekday === "daily" ? null : Number(weekday),
                changed_only: changed,
              });
              setSchedule(false);
              toast.success(t("studio.scheduled"));
              onRefresh();
            } catch (e) {
              if (!(e instanceof APIError && e.status === 401)) setError(e);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            {t("studio.frequency")}
            <select
              value={weekday}
              onChange={(e) => setWeekday(e.target.value)}
            >
              <option value="daily">{t("studio.daily")}</option>
              {[0, 1, 2, 3, 4, 5, 6].map((d) => (
                <option key={d} value={d}>
                  {t(`studio.weekday.${d}`)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t("studio.time")}
            <input
              type="time"
              required
              value={time}
              onChange={(e) => setTime(e.target.value)}
            />
          </label>
          <label>
            {t("studio.timezone")}
            <input
              required
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
            />
          </label>
          <label className="studio-check">
            <input
              type="checkbox"
              checked={changed}
              onChange={(e) => setChanged(e.target.checked)}
            />
            {t("studio.changedOnly")}
          </label>
          <p className="caption muted">{t("studio.scheduleHelp")}</p>
          <div className="dialog-actions">
            <button className="primary" disabled={busy}>
              {t("studio.saveSchedule")}
            </button>
          </div>
          {error != null && <ErrorState error={errorText(error, t)} />}
        </form>
      </Modal>
      <Modal
        title={t("studio.podcast")}
        description={t("studio.feedHelp")}
        open={feedDialog}
        onOpenChange={setFeedDialog}
      >
        <div className="studio-form">
          {feed && (
            <label>
              {t("studio.feedURL")}
              <input readOnly value={feed} onFocus={(e) => e.target.select()} />
            </label>
          )}
          <Confirm
            title={t("studio.createFeed")}
            description={t("studio.rotateFeedConfirm")}
            onConfirm={async () => {
              setBusy(true);
              try {
                setFeed((await studioAPI.feed(nb)).url);
              } catch (e) {
                if (!(e instanceof APIError && e.status === 401)) setError(e);
              } finally {
                setBusy(false);
              }
            }}
          >
            <button disabled={busy}>{t("studio.createFeed")}</button>
          </Confirm>
          {error != null && <ErrorState error={errorText(error, t)} />}
        </div>
      </Modal>
    </article>
  );
}
function Refs({
  refs,
  citations,
  onCitation,
}: {
  refs?: number[];
  citations: Citation[];
  onCitation: Cite;
}) {
  return (
    <>
      {(refs ?? []).map((r) => {
        const c = citations.find((c) => c.marker === r);
        return c ? (
          <CitationChip key={r} citation={c} onClick={onCitation} />
        ) : null;
      })}
    </>
  );
}
function Claim({
  unit,
  citations,
  onCitation,
}: {
  unit: Unit;
  citations: Citation[];
  onCitation: Cite;
}) {
  const { t } = useI18n();
  return (
    <div className="studio-claim">
      <Markdown
        text={unit.text}
        citations={citations.filter((citation) =>
          unit.refs?.includes(citation.marker),
        )}
        onCitation={onCitation}
        trailingMarkers={unit.refs}
      />
      <div className="row wrap">
        {unit.unverified && (
          <span
            className="caption text-warning studio-unverified"
            data-testid="unit-unverified"
          >
            {t("studio.unverified")}
            {unit.unverified_reason ? `: ${unit.unverified_reason}` : ""}
          </span>
        )}
      </div>
    </div>
  );
}
function Tree({
  unit,
  citations,
  onCitation,
}: {
  unit: Unit;
  citations: Citation[];
  onCitation: Cite;
}) {
  const { t } = useI18n();
  return unit.children?.length ? (
    <details open>
      <summary>
        {unit.text}
        <Refs refs={unit.refs} citations={citations} onCitation={onCitation} />
        {unit.unverified && (
          <span
            className="caption text-warning studio-unverified"
            data-testid="unit-unverified"
          >
            {t("studio.unverified")}
            {unit.unverified_reason ? `: ${unit.unverified_reason}` : ""}
          </span>
        )}
      </summary>
      <div className="studio-tree-children">
        {unit.children.map((child, i) => (
          <Tree
            key={i}
            unit={child}
            citations={citations}
            onCitation={onCitation}
          />
        ))}
      </div>
    </details>
  ) : (
    <div className="studio-tree-leaf">
      <Claim unit={unit} citations={citations} onCitation={onCitation} />
    </div>
  );
}
function StudyPlayer({
  units,
  quiz,
  citations,
  onCitation,
  panel,
}: {
  units: Unit[];
  quiz: boolean;
  citations: Citation[];
  onCitation: Cite;
  panel: boolean;
}) {
  const { t } = useI18n();
  const [index, setIndex] = useState(0);
  const [reveal, setReveal] = useState(false);
  const [answer, setAnswer] = useState<number>();
  const unit = units[index];
  const move = (i: number) => {
    setIndex(i);
    setReveal(false);
    setAnswer(undefined);
  };
  return (
    <section className="studio-player">
      <p className="caption muted">
        {t("studio.cardCount", { current: index + 1, total: units.length })}
      </p>
      <h4>{unit.question}</h4>
      {!reveal && unit.unverified && (
        <span
          className="caption text-warning studio-unverified"
          data-testid="unit-unverified"
        >
          {t("studio.unverified")}
          {unit.unverified_reason ? `: ${unit.unverified_reason}` : ""}
        </span>
      )}
      {quiz && (
        <fieldset disabled={reveal}>
          <legend className="sr-only">{t("studio.chooseAnswer")}</legend>
          {unit.choices?.map((choice, i) => (
            <label className="studio-choice" key={i}>
              <input
                type="radio"
                name="quiz-answer"
                checked={answer === i}
                onChange={() => setAnswer(i)}
              />
              {choice}
            </label>
          ))}
        </fieldset>
      )}
      {reveal ? (
        <div aria-live="polite">
          {quiz && (
            <strong>
              {t(
                answer === unit.correct ? "studio.correct" : "studio.incorrect",
              )}
            </strong>
          )}
          <Claim unit={unit} citations={citations} onCitation={onCitation} />
        </div>
      ) : (
        <button
          className={panel ? "secondary" : "primary"}
          disabled={quiz && answer === undefined}
          onClick={() => setReveal(true)}
        >
          {t(quiz ? "studio.checkAnswer" : "studio.reveal")}
        </button>
      )}
      <div className="row">
        <button disabled={index === 0} onClick={() => move(index - 1)}>
          {t("studio.previous")}
        </button>
        <button
          disabled={index === units.length - 1}
          onClick={() => move(index + 1)}
        >
          {t("studio.next")}
        </button>
      </div>
    </section>
  );
}
const timestamp = (n: number) =>
  `${Math.floor(n / 60)}:${String(Math.floor(n % 60)).padStart(2, "0")}`;
function AudioViewer({
  nb,
  artifact: a,
  onCitation,
}: {
  nb: string;
  artifact: Artifact;
  onCitation: Cite;
}) {
  const { t } = useI18n();
  const player = useRef<HTMLAudioElement>(null);
  const [speed, setSpeed] = useState("1");
  const [current, setCurrent] = useState(0);
  const [error, setError] = useState(false);
  const info = a.content.audio;
  const seek = (seconds: number) => {
    if (player.current) {
      player.current.currentTime = seconds;
      setCurrent(seconds);
    }
  };
  return (
    <div className="studio-audio">
      {info?.enabled ? (
        <>
          <audio
            ref={player}
            controls
            preload="metadata"
            src={studioAPI.audio(nb, a.id)}
            onTimeUpdate={() => setCurrent(player.current?.currentTime ?? 0)}
            onError={() => setError(true)}
            aria-label={t("studio.audioPlayer")}
          />
          <div className="row wrap">
            <label>
              {t("studio.speed")}
              <select
                aria-label={t("studio.speed")}
                value={speed}
                onChange={(e) => {
                  setSpeed(e.target.value);
                  if (player.current)
                    player.current.playbackRate = Number(e.target.value);
                }}
              >
                {[0.75, 1, 1.25, 1.5, 2].map((v) => (
                  <option key={v} value={v}>
                    {t("studio.speedValue", { value: v })}
                  </option>
                ))}
              </select>
            </label>
            <span className="caption muted">
              {timestamp(info.duration ?? 0)}
            </span>
            <a className="button" href={studioAPI.audio(nb, a.id)} download>
              {t("studio.download")}
            </a>
          </div>
          {info.provider === "fake" && (
            <p className="caption muted">{t("studio.fakeAudio")}</p>
          )}
          {error && (
            <ErrorState
              error={t("studio.audioError")}
              retry={() => {
                setError(false);
                player.current?.load();
              }}
            />
          )}
          <h4>{t("studio.chapters")}</h4>
          <div className="studio-chapters">
            {info.chapters?.map((c, i) => (
              <button key={i} onClick={() => seek(c.start)}>
                <span className="caption muted">{timestamp(c.start)}</span>
                {c.title}
              </button>
            ))}
          </div>
          <h4>{t("studio.transcript")}</h4>
          {info.transcript?.map((line, i) => (
            <div
              className="studio-transcript-line"
              data-active={current >= line.start && current < line.end}
              key={i}
            >
              <button
                className="plain"
                disabled={Boolean(line.unverified)}
                onClick={() => seek(line.start)}
              >
                <span className="caption muted">
                  {line.unverified
                    ? t("studio.notSpoken")
                    : timestamp(line.start)}{" "}
                  · {line.name}
                </span>
                <span>{line.text}</span>
              </button>
              <span>
                <Refs
                  refs={line.refs}
                  citations={a.citations}
                  onCitation={onCitation}
                />
                {line.unverified && (
                  <span
                    className="caption text-warning studio-unverified"
                    data-testid="unit-unverified"
                  >
                    {t("studio.unverified")}
                    {line.unverified_reason
                      ? `: ${line.unverified_reason}`
                      : ""}
                  </span>
                )}
              </span>
            </div>
          ))}
        </>
      ) : (
        <>
          <p className="muted">
            {t(
              a.state === "failed" ||
                a.state === "cancelled" ||
                Boolean(a.last_error)
                ? "studio.speechFailedScript"
                : "studio.scriptFallback",
            )}
          </p>
          {(a.content.sections ?? []).map((s) => (
            <section key={s.id}>
              <h4>{s.title}</h4>
              {s.units.map((u, i) => (
                <div key={i}>
                  <strong className="caption">
                    {a.parameters.hosts?.[(u.speaker ?? 1) - 1]?.name}
                  </strong>
                  <Claim
                    unit={u}
                    citations={a.citations}
                    onCitation={onCitation}
                  />
                </div>
              ))}
            </section>
          ))}
        </>
      )}
    </div>
  );
}
