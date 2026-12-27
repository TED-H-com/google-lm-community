"""``glm archive``: export, verify, show, import, copy, backup and status of notebook archives.

Exit codes: 0 success; 1 the operation failed (database, file system); 2 usage error;
3 the archive is damaged, truncated, encrypted with another passphrase or not an archive;
4 refused (target not empty or not prepared, newer archive, confirmation mismatch).
Progress goes to stderr (one updating line on a terminal, one line per step otherwise);
the result goes to stdout, as JSON with ``--json``. Passphrases come from
``--passphrase-file``, ``GLM_ARCHIVE_PASSPHRASE_FILE``, ``GLM_ARCHIVE_PASSPHRASE`` or a prompt,
never from a command-line value.
"""

import asyncio
import getpass
import json
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

import typer
from fastapi.encoders import jsonable_encoder

from glm.archive import backup as backups
from glm.archive.container import ENCRYPTED, MAGIC
from glm.archive.crypto import normalize
from glm.archive.errors import ArchiveError, ConfirmationMismatch, PassphraseRequired
from glm.archive.export import export_file
from glm.archive.restore import clear_restore_mark, restore_file, target_state, verify_file
from glm.archive.settings import ArchiveSettings
from glm.cli.common import SESSION_LIMIT_MESSAGE
from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import session_limit
from glm.store import archive as store

app = typer.Typer(help="Back up, verify, restore, copy and move notebooks as archive files.")

JsonOption = Annotated[bool, typer.Option("--json", help="Print the result as JSON.")]
PassphraseFile = Annotated[
    Path | None,
    typer.Option(
        "--passphrase-file", help="Read the passphrase from this file (first line).", dir_okay=False
    ),
]


class Reporter:
    """Progress on stderr: a live line on a terminal, short lines otherwise."""

    def __init__(self, verb: str) -> None:
        self.verb = verb
        self.tty = sys.stderr.isatty()
        self.last = 0.0
        self.key: tuple[Any, ...] | None = None

    def __call__(self, event: dict[str, Any]) -> None:
        phase = event.get("phase")
        table = event.get("table")
        parts = [f"{self.verb}: {phase}"]
        if table:
            parts.append(str(table).lower())
        if event.get("tables_total"):
            parts.append(f"{event.get('tables_done', 0)}/{event['tables_total']} tables")
        if event.get("rows_total"):
            parts.append(f"{event.get('rows_done', 0):,}/{event['rows_total']:,} rows")
        done = event.get("bytes_done", event.get("bytes"))
        if done:
            total = event.get("bytes_total")
            parts.append(f"{_size(done)}" + (f"/{_size(total)}" if total else ""))
        line = " · ".join(parts)
        if self.tty:
            now = time.monotonic()
            if now - self.last >= 0.1 or phase in ("done",):
                self.last = now
                sys.stderr.write("\r\x1b[2K" + line[:200])
                sys.stderr.flush()
            return
        key = (phase, event.get("tables_done"))
        if key != self.key:
            self.key = key
            sys.stderr.write(line + "\n")
            sys.stderr.flush()

    def close(self) -> None:
        if self.tty and self.last:
            sys.stderr.write("\r\x1b[2K")
            sys.stderr.flush()


def _size(value: Any) -> str:
    number = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if number < 1024 or unit == "GB":
            return f"{number:.0f} {unit}" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1024
    return str(value)


def _emit(result: Any, as_json: bool, human: Callable[[Any], list[str]]) -> None:
    if as_json:
        typer.echo(json.dumps(jsonable_encoder(result), ensure_ascii=False, indent=2))
    else:
        for line in human(result):
            typer.echo(line)


def _fail(exc: BaseException) -> typer.Exit:
    if isinstance(exc, Exception) and session_limit(exc):
        typer.echo(f"Error: {SESSION_LIMIT_MESSAGE}", err=True)
        return typer.Exit(1)
    if isinstance(exc, ArchiveError):
        typer.echo(f"Error: {exc.detail}", err=True)
        return typer.Exit(exc.exit_code)
    if isinstance(exc, KeyError):
        typer.echo(f"Error: unknown notebook {exc.args[0]!r} (not in the databases file)", err=True)
        return typer.Exit(2)
    message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    typer.echo(f"Error: {message}", err=True)
    return typer.Exit(1)


def _run(operation: Callable[[DatabaseRegistry], Awaitable[Any]]) -> Any:
    async def invoke() -> Any:
        registry = DatabaseRegistry()
        try:
            return await operation(registry)
        finally:
            await registry.close()

    try:
        return asyncio.run(invoke())
    except KeyboardInterrupt:
        typer.echo("Interrupted", err=True)
        raise typer.Exit(130) from None
    except typer.Exit:
        raise
    except Exception as exc:
        raise _fail(exc) from exc


def _read_secret_file(path: Path) -> str:
    expanded = path.expanduser()
    if not str(path).strip() or not expanded.is_file():
        raise ArchiveError(f"No such passphrase file: {path}")
    text = expanded.read_text(encoding="utf-8")
    line = text.splitlines()[0] if text else ""
    normalize(line)
    return line


def _has_tty() -> bool:
    return sys.stdin.isatty()


def passphrase(*, file: Path | None, encrypting: bool) -> str:
    """Passphrase from a file, the environment or a prompt; never from an argument value."""
    settings = ArchiveSettings()
    if file is not None:
        return _read_secret_file(file)
    if settings.passphrase_file is not None:
        return _read_secret_file(Path(settings.passphrase_file))
    if settings.passphrase is not None:
        normalize(settings.passphrase)
        return settings.passphrase
    if not _has_tty():
        raise PassphraseRequired(
            "A passphrase is needed: use --passphrase-file, GLM_ARCHIVE_PASSPHRASE_FILE or "
            "GLM_ARCHIVE_PASSPHRASE (no terminal to prompt on)."
        )
    first = getpass.getpass("Archive passphrase: ")
    normalize(first)
    if encrypting and getpass.getpass("Repeat the passphrase: ") != first:
        raise PassphraseRequired("The two passphrases differ; nothing was written.")
    return first


def encrypted(path: Path) -> bool:
    with path.open("rb") as file:
        preamble = file.read(len(MAGIC) + 1)
    return (
        len(preamble) == len(MAGIC) + 1
        and preamble[:-1] == MAGIC
        and bool(preamble[-1] & ENCRYPTED)
    )


def _reading_passphrase(path: Path, file: Path | None) -> str | None:
    if not path.is_file():
        raise ArchiveError(f"No such archive file: {path}")
    settings = ArchiveSettings()
    supplied = (
        file is not None or settings.passphrase_file is not None or settings.passphrase is not None
    )
    return passphrase(file=file, encrypting=False) if (supplied or encrypted(path)) else None


@app.command("export")
def export_command(
    slug: str,
    output: Annotated[Path, typer.Option("-o", "--output", help="Archive file to write.")],
    without_credentials: Annotated[
        bool,
        typer.Option(
            "--without-credentials",
            help="Leave out access tokens and other credential material (for handing over).",
        ),
    ] = False,
    plain_credentials: Annotated[
        bool,
        typer.Option(
            "--plain-credentials",
            help="Include access tokens and credentials in an unencrypted archive.",
        ),
    ] = False,
    encrypt: Annotated[bool, typer.Option("--encrypt", help="Encrypt with a passphrase.")] = False,
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite", help="Replace an existing destination file. 覆寫既有目的地檔案。"
        ),
    ] = False,
    passphrase_file: PassphraseFile = None,
    as_json: JsonOption = False,
) -> None:
    """Write one notebook as an archive file (a consistent snapshot; the notebook stays usable)."""
    if without_credentials and plain_credentials:
        typer.echo(
            "Error: choose either --without-credentials or --plain-credentials, not both.",
            err=True,
        )
        raise typer.Exit(2)
    want_encrypt = encrypt or passphrase_file is not None
    if not want_encrypt and not without_credentials and not plain_credentials:
        typer.echo(
            "Error: refusing to write credentials into an unencrypted archive. "
            "Choose --encrypt, --without-credentials, or --plain-credentials.",
            err=True,
        )
        raise typer.Exit(2)
    try:
        secret = passphrase(file=passphrase_file, encrypting=True) if want_encrypt else None
    except ArchiveError as exc:
        raise _fail(exc) from exc
    reporter = Reporter("export")

    async def operation(registry: DatabaseRegistry) -> dict[str, Any]:
        try:
            return await export_file(
                registry,
                slug,
                output,
                without_credentials=without_credentials,
                passphrase=secret,
                progress=reporter,
                actor="user:cli",
                overwrite=overwrite,
            )
        finally:
            reporter.close()

    result = _run(operation)
    _emit(
        result,
        as_json,
        lambda r: [
            f"Wrote {r['path']} ({_size(r['bytes'])}, {r['rows']:,} rows in {r['tables']} tables, "
            f"{r['seconds']} s)",
            f"Snapshot: {r['snapshot']['at']} · schema {r['schema_version']:03d}"
            + (" · encrypted" if r["encrypted"] else "")
            + (" · without credentials" if r["without_credentials"] else ""),
            "Verified: yes" if r.get("verified") else "Verified: no",
        ],
    )


def _manifest_lines(manifest: dict[str, Any], *, verified: bool) -> list[str]:
    book = manifest.get("notebook", {})
    lines = [
        f"Archive: google-lm notebook archive, format {manifest.get('format_version')}"
        + (", encrypted" if manifest.get("encrypted") else ""),
        f"Notebook: {book.get('title')} ({book.get('id')})",
        f"Made: {manifest.get('created_at')} by google-lm "
        f"{manifest.get('software', {}).get('version')}; snapshot "
        f"{manifest.get('snapshot', {}).get('at')}",
        f"Schema: migration {manifest.get('schema_version', 0):03d} "
        f"({len(manifest.get('migrations', []))} migrations)",
        "Credentials: " + ("left out" if manifest.get("without_credentials") else "included"),
    ]
    for item in manifest.get("embedding_sets", []):
        lines.append(
            f"Embeddings: {item['provider']} {item['model']} ({item['dims']} dims)"
            + (" active" if item.get("active") else "")
        )
    contents = manifest.get("contents", {})
    lines.append(f"Tables ({len(manifest.get('tables', []))}):")
    for table in manifest.get("tables", []):
        info = contents.get(table["name"], {})
        note = f"  — {table['omitted']}" if table.get("omitted") else ""
        lines.append(f"  {table['name'].lower():32} {info.get('rows', 0):>10,} rows{note}")
    lines.append(f"Size: {_size(manifest.get('file_bytes'))}")
    if verified:
        lines.append("Verified: every table and the whole file match their checksums")
    return lines


@app.command("verify")
def verify_command(
    file: Path, passphrase_file: PassphraseFile = None, as_json: JsonOption = False
) -> None:
    """Check an archive completely without a database (exit 3 if damaged)."""
    try:
        secret = _reading_passphrase(file, passphrase_file)
        started = time.monotonic()
        manifest = verify_file(file, secret)
    except Exception as exc:
        raise _fail(exc) from exc
    result = {
        "ok": True,
        "file": str(file),
        "seconds": round(time.monotonic() - started, 3),
        "notebook": manifest.get("notebook"),
        "schema_version": manifest.get("schema_version"),
        "tables": manifest.get("contents"),
    }
    _emit(
        result,
        as_json,
        lambda r: [
            f"OK: {r['file']} is complete and undamaged ({len(r['tables'])} tables, "
            f"{sum(t['rows'] for t in r['tables'].values()):,} rows, {r['seconds']} s)"
        ],
    )


@app.command("show")
def show_command(
    file: Path, passphrase_file: PassphraseFile = None, as_json: JsonOption = False
) -> None:
    """Print an archive's manifest (reads and checks the whole file)."""
    try:
        secret = _reading_passphrase(file, passphrase_file)
        manifest = verify_file(file, secret)
    except Exception as exc:
        raise _fail(exc) from exc
    _emit(manifest, as_json, lambda m: _manifest_lines(m, verified=True))


def _confirm_replace(slug: str, yes_replace: str | None) -> str:
    if yes_replace is not None:
        if yes_replace != slug:
            raise ConfirmationMismatch(
                f"--yes-replace {yes_replace} does not match --into {slug}; nothing was changed."
            )
        return slug
    if not sys.stdin.isatty():
        raise ConfirmationMismatch(
            f"Replacing {slug} deletes its content. In scripts pass --yes-replace {slug}."
        )
    typed = typer.prompt(
        f"Replacing deletes everything in notebook {slug!r}. Type the slug to confirm"
    )
    if typed.strip() != slug:
        raise ConfirmationMismatch("The typed slug does not match; nothing was changed.")
    return slug


def _restore_lines(result: dict[str, Any]) -> list[str]:
    lines = [
        f"Restored {result['archive'].get('notebook_title')} into {result['slug']}: "
        f"{result['rows']:,} rows in {len(result['tables'])} tables "
        f"({result['seconds'].get('total')} s, {result['calls']['total']:,} database calls)"
    ]
    cred = result.get("credentials")
    if isinstance(cred, dict):
        if cred.get("with_credentials"):
            lines.append(
                f"Credentials: {cred.get('rows_loaded', 0):,} rows and "
                f"{cred.get('values_loaded', 0):,} values loaded "
                f"({cred.get('rows_left_out', 0):,} rows, "
                f"{cred.get('values_left_out', 0):,} values left out)"
            )
        else:
            lines.append(
                f"Credentials: left out ({cred.get('rows_left_out', 0):,} rows and "
                f"{cred.get('values_left_out', 0):,} values skipped; "
                f"{cred.get('rows_loaded', 0):,} rows, "
                f"{cred.get('values_loaded', 0):,} values loaded)"
            )
    verification = result.get("verification")
    if verification is None:
        lines.append("Verification: skipped (--no-verify)")
    else:
        lines.append(
            "Verification: every table matches the archive"
            if verification["ok"]
            else "Verification: FAILED"
        )
        for table in verification["tables"]:
            if not table["ok"] or table.get("detail"):
                lines.append(f"  {table['table']}: {table.get('detail') or 'ok'}")
    search = result.get("search", {})
    lines.append(
        f"Search check: keyword {search.get('text_index')}, nearest {search.get('vector_index')}"
    )
    if result.get("reembedding"):
        lines.append(
            "Archived passage vectors are incomplete or incompatible. "
            "The worker will rebuild them (job notebook.reembed)."
        )
    if result.get("migrations_applied_after_load"):
        lines.append(f"Upgraded: migrations {result['migrations_applied_after_load']}")
    return lines


@app.command("import")
def import_command(
    file: Path,
    into: Annotated[str, typer.Option("--into", help="Slug of the prepared target notebook.")],
    with_credentials: Annotated[
        bool,
        typer.Option(
            "--with-credentials",
            help="Bring access tokens and channel credentials (only for your own backup).",
        ),
    ] = False,
    replace: Annotated[
        bool, typer.Option("--replace", help="Empty the target first (asks for its slug).")
    ] = False,
    yes_replace: Annotated[
        str | None, typer.Option("--yes-replace", help="Confirm --replace for scripts: SLUG.")
    ] = None,
    no_verify: Annotated[
        bool, typer.Option("--no-verify", help="Skip comparing the result with the manifest.")
    ] = False,
    passphrase_file: PassphraseFile = None,
    as_json: JsonOption = False,
) -> None:
    """Restore an archive into an empty notebook prepared with glm db bootstrap and init."""
    try:
        secret = _reading_passphrase(file, passphrase_file)
        confirm = _confirm_replace(into, yes_replace) if (replace or yes_replace) else None
    except Exception as exc:
        raise _fail(exc) from exc
    reporter = Reporter("import")

    async def operation(registry: DatabaseRegistry) -> dict[str, Any]:
        try:
            return await restore_file(
                registry,
                into,
                file,
                passphrase=secret,
                with_credentials=with_credentials,
                replace=confirm is not None,
                confirm=confirm,
                verify=not no_verify,
                actor="user:cli",
                progress=reporter,
            )
        finally:
            reporter.close()

    _emit(_run(operation), as_json, _restore_lines)


@app.command("copy")
def copy_command(
    source_slug: str,
    target_slug: str,
    with_credentials: Annotated[
        bool,
        typer.Option(
            "--with-credentials",
            help="Bring access tokens and channel credentials into the copy.",
        ),
    ] = False,
    without_credentials: Annotated[
        bool, typer.Option("--without-credentials", help="Leave out credential material.")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Copy a notebook into another prepared, empty notebook (no archive file is kept)."""
    if with_credentials and without_credentials:
        typer.echo(
            "Error: choose either --with-credentials or --without-credentials, not both.",
            err=True,
        )
        raise typer.Exit(2)
    reporter = Reporter("copy")

    async def operation(registry: DatabaseRegistry) -> dict[str, Any]:
        try:
            return await backups.copy(
                registry,
                source_slug,
                target_slug,
                with_credentials=with_credentials,
                without_credentials=True if without_credentials else None,
                spool_dir=Settings().spool_dir.expanduser(),
                progress=reporter,
            )
        finally:
            reporter.close()

    _emit(
        _run(operation),
        as_json,
        lambda r: [f"Copied {r['source']} to {r['target']}"] + _restore_lines(r["restore"]),
    )


@app.command("backup")
def backup_command(
    slugs: Annotated[list[str] | None, typer.Argument(help="Notebooks to back up.")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Back up every configured notebook.")] = False,
    directory: Annotated[
        Path, typer.Option("--dir", help="Directory for the archive files.", file_okay=False)
    ] = Path("."),
    keep: Annotated[
        int | None,
        typer.Option("--keep", min=1, help="Keep the newest N files per notebook."),
    ] = None,
    without_credentials: Annotated[
        bool,
        typer.Option(
            "--without-credentials",
            help="Leave out access tokens and other credential material.",
        ),
    ] = False,
    plain_credentials: Annotated[
        bool,
        typer.Option(
            "--plain-credentials",
            help="Include access tokens and credentials even when no passphrase is configured.",
        ),
    ] = False,
    encrypt: Annotated[bool, typer.Option("--encrypt", help="Encrypt with a passphrase.")] = False,
    passphrase_file: PassphraseFile = None,
    as_json: JsonOption = False,
) -> None:
    """One verified archive per notebook, named SLUG-YYYYMMDDTHHMMSSZ[-N].glma; for timers."""
    if bool(slugs) == all_:
        typer.echo("Error: name one or more notebooks, or use --all", err=True)
        raise typer.Exit(2)
    if without_credentials and plain_credentials:
        typer.echo(
            "Error: choose either --without-credentials or --plain-credentials, not both.",
            err=True,
        )
        raise typer.Exit(2)
    settings = ArchiveSettings()
    want_encrypt = (
        encrypt
        or passphrase_file is not None
        or settings.passphrase_file is not None
        or settings.passphrase is not None
    )
    try:
        secret = passphrase(file=passphrase_file, encrypting=True) if want_encrypt else None
    except ArchiveError as exc:
        raise _fail(exc) from exc
    effective_without = without_credentials or (secret is None and not plain_credentials)

    async def operation(registry: DatabaseRegistry) -> list[dict[str, Any]]:
        names = list(await registry.entries()) if all_ else list(slugs or [])
        return await backups.backup(
            registry,
            names,
            directory,
            keep=keep,
            passphrase=secret,
            without_credentials=effective_without,
            plain_credentials=plain_credentials,
            progress=lambda slug: Reporter(f"backup {slug}"),
        )

    if as_json and secret is None and effective_without:
        typer.echo(
            "No passphrase configured: backups are unencrypted and omit credentials.", err=True
        )
    results = _run(operation)
    failed = [r for r in results if not r["ok"]]
    if as_json:
        typer.echo(json.dumps(jsonable_encoder(results), ensure_ascii=False, indent=2))
    else:
        for item in results:
            if item["ok"]:
                removed = f", removed {len(item['removed'])} old" if item["removed"] else ""
                cred_note = ""
                if item.get("without_credentials"):
                    cred_note = (
                        " (without credentials: no passphrase configured)"
                        if not item.get("encrypted") and not without_credentials
                        else " (without credentials)"
                    )
                typer.echo(
                    f"backup ok: {item['slug']}: {item['file']} "
                    f"({_size(item['bytes'])}{removed}){cred_note}"
                )
    for item in failed:
        typer.echo(f"backup failed: {item['slug']}: {item['error']}", err=True)
    if failed:
        raise typer.Exit(1)


@app.command("status")
def status_command(slug: str, as_json: JsonOption = False) -> None:
    """Whether a notebook can take a restore, and whether a restore is incomplete."""

    async def operation(registry: DatabaseRegistry) -> dict[str, Any]:
        async with store.session(registry, slug, call_timeout=60) as conn:
            state = await target_state(conn)
        state.pop("schema", None)
        mark = state.pop("mark", None)
        state["restore"] = (
            {
                "state": "incomplete" if mark["state"] != "restoring" else "restoring",
                "phase": mark["phase"],
                "started_at": mark["started_at"],
                "updated_at": mark["updated_at"],
                "actor": mark["actor"],
                "archive": mark["archive"],
                "error": mark["error"],
            }
            if mark
            else None
        )
        return state

    result = _run(operation)

    def human(r: dict[str, Any]) -> list[str]:
        if r["restore"]:
            item = r["restore"]
            return [
                f"{slug}: restore incomplete (phase {item['phase']}, last progress "
                f"{item['updated_at']}). Run the same `glm archive import` again to start over."
            ] + ([f"Last error: {item['error']}"] if item.get("error") else [])
        if r["state"] != "ready":
            return [f"{slug}: {r['state']}; prepare it with glm db bootstrap and glm db init"]
        if r["empty"]:
            return [f"{slug}: ready and empty; it can take a restore"]
        listed = ", ".join(f"{c['table']} ({c['rows']})" for c in r["content"])
        return [f"{slug}: holds content ({listed}); restore needs an empty notebook or --replace"]

    _emit(result, as_json, human)
    if result["restore"]:
        raise typer.Exit(4)


@app.command("restore-clear")
def restore_clear_command(slug: str, as_json: JsonOption = False) -> None:
    """Clear a leftover restore mark when the notebook schema is intact."""

    async def operation(registry: DatabaseRegistry) -> dict[str, Any]:
        return await clear_restore_mark(registry, slug)

    result = _run(operation)

    def human(r: dict[str, Any]) -> list[str]:
        if not r.get("cleared"):
            return [f"{slug}: {r.get('detail') or 'no restore mark present'}"]
        book = r.get("notebook") or {}
        return [
            f"{slug}: cleared restore mark (was {r.get('previous_state')} in phase "
            f"{r.get('previous_phase')}); notebook {book.get('title')!r} is ready "
            f"({r.get('tables')} tables intact)."
        ]

    _emit(result, as_json, human)
