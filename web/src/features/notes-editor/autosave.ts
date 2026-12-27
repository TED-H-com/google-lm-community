import { APIError } from "../../api/client";
import { notesAPI, type NoteSnapshot } from "./api";
export type SaveState = "saved" | "dirty" | "saving" | "offline" | "conflict";
/** One serialized save queue per open note. Never persists editor JSON or browser drafts. */
export class NoteAutosave {
  text: string;
  title: string;
  mode: "blocks" | "markdown" = "blocks";
  state: SaveState = "saved";
  error: unknown;
  theirs?: NoteSnapshot;
  composing = false;
  private timer?: ReturnType<typeof setTimeout>;
  private flight?: Promise<void>;
  private disposed = false;
  private creationKey = crypto.randomUUID();
  private copyKey = crypto.randomUUID();
  constructor(
    public nb: string,
    public base: NoteSnapshot,
    private changed: () => void,
  ) {
    this.text = base.text;
    this.title = base.title ?? "";
  }
  get dirty() {
    return (
      this.text !== this.base.text || this.title !== (this.base.title ?? "")
    );
  }
  edit(text: string, title = this.title) {
    this.text = text;
    this.title = title;
    if (this.state !== "conflict") this.state = this.dirty ? "dirty" : "saved";
    this.changed();
    this.schedule();
  }
  schedule() {
    clearTimeout(this.timer);
    if (
      !this.disposed &&
      !this.composing &&
      this.dirty &&
      this.state !== "conflict"
    )
      this.timer = setTimeout(() => void this.flush(), 650);
  }
  flush(keepalive = false): Promise<void> {
    clearTimeout(this.timer);
    if (this.flight) return this.flight;
    if (!this.dirty || this.composing || this.state === "conflict")
      return Promise.resolve();
    this.flight = this.run(keepalive).finally(() => {
      this.flight = undefined;
    });
    return this.flight;
  }
  private async run(keepalive: boolean) {
    while (this.dirty && this.state !== "conflict") {
      const text = this.text,
        rawTitle = this.title.trim(),
        title = rawTitle || null;
      this.title = rawTitle;
      this.state = "saving";
      this.error = undefined;
      this.changed();
      try {
        const next = this.base.id
          ? await notesAPI.save(this.nb, this.base, text, title, keepalive)
          : await notesAPI.create(
              this.nb,
              text,
              title,
              this.base.provenance,
              this.creationKey,
              keepalive,
            );
        if (next.text !== text || (next.title ?? null) !== title) {
          this.theirs = next;
          this.state = "conflict";
          this.changed();
          return;
        }
        this.base = next;
        this.state = this.dirty ? "dirty" : "saved";
        this.changed();
      } catch (error) {
        this.error = error;
        if (error instanceof APIError && error.code === "version_conflict") {
          try {
            const latest = await notesAPI.get(this.nb, this.base.id);
            // An accepted request whose response was lost, or our own completed ingestion.
            if (
              (latest.text === text && (latest.title ?? null) === title) ||
              (latest.text === this.base.text &&
                (latest.title ?? "") === (this.base.title ?? "") &&
                latest.revision === this.base.revision)
            ) {
              this.base = latest;
              this.state = this.dirty ? "dirty" : "saved";
              this.changed();
              continue;
            }
            this.theirs = latest;
            this.state = "conflict";
          } catch {
            this.state = "offline";
          }
        } else this.state = "offline";
        this.changed();
        return;
      }
    }
  }
  async resolve(choice: "mine" | "theirs" | "both") {
    if (!this.theirs) return;
    if (choice === "both") {
      const copy = await notesAPI.create(
        this.nb,
        this.text,
        this.title.trim() || null,
        this.base.provenance,
        this.copyKey,
      );
      this.copyKey = crypto.randomUUID();
      this.base = copy;
    } else this.base = this.theirs;
    if (choice === "theirs") {
      this.text = this.base.text;
      this.title = this.base.title ?? "";
    }
    this.theirs = undefined;
    this.state = this.dirty ? "dirty" : "saved";
    this.changed();
    if (choice === "mine") await this.flush();
  }
  subscribe(changed: () => void) {
    this.changed = changed;
  }
  activate() {
    this.disposed = false;
    if (
      this.dirty &&
      (this.state === "dirty" ||
        (this.error instanceof APIError && this.error.status === 401))
    ) {
      this.error = undefined;
      this.state = "dirty";
      void this.flush();
    }
  }
  dispose() {
    this.disposed = true;
    clearTimeout(this.timer);
  }
}
