"""Read systemd EnvironmentFile values without shell expansion or execution."""

import os
import pwd
import re
import sys
from collections.abc import Iterator
from pathlib import Path


class ServiceEnvError(ValueError):
    def __init__(self, line: int, detail: str) -> None:
        self.line = line
        self.detail = detail
        super().__init__(f"service.env:{line}: {detail}")


def quote(value: str) -> str:
    if any(c in value for c in "\n\r\x00"):
        raise ValueError("Environment values must fit one line")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def read(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8", newline="") as file:
        return {key: value for key, value, _, _ in assignments(file.read())}


def assignments(text: str) -> Iterator[tuple[str, str, int, int]]:
    """Yield each assignment and its full text span, including continuations."""
    for offset, char in enumerate(text):
        cp = ord(char)
        if cp in {0, 0xFEFF} or 0xFDD0 <= cp <= 0xFDEF or cp & 0xFFFF in {0xFFFE, 0xFFFF}:
            raise ServiceEnvError(text.count("\n", 0, offset) + 1, "invalid Unicode character")
    offset = 0
    while offset < len(text):
        start = offset
        lineno = text.count("\n", 0, offset) + 1
        end = text.find("\n", offset)
        end = len(text) if end < 0 else end
        line = text[offset:end]
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            offset = end + 1
            continue
        if re.match(r"^export(?:\s+|$)", stripped):
            match = re.match(r"export\s+([A-Za-z_][A-Za-z_0-9]*)\s*=", stripped)
            suggestion = match.group(1) if match else "KEY"
            raise ServiceEnvError(
                lineno,
                "'export' is not allowed in service.env; "
                f"write {suggestion}=\"value\" without 'export'",
            )
        key, separator, _ = line.partition("=")
        key = key.strip()
        if not separator:
            offset = end + 1
            continue  # systemd ignores lines without an assignment.
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            raise ServiceEnvError(
                lineno,
                'invalid variable assignment; write KEY="value" '
                "and put # comments on their own line",
            )
        offset += line.index("=") + 1
        value: list[str] = []
        state = "leading"
        closed_quote = False
        trailing = 0
        while offset < len(text):
            char = text[offset]
            offset += 1
            if state in {"leading", "unquoted"} and char == "\n":
                break
            if state == "leading":
                if char in " \t\r":
                    continue
                if char == "#" and closed_quote:
                    raise ServiceEnvError(lineno, "put inline '#' comments on their own line")
                if char in "'\"":
                    state = char
                    continue
                state = "unquoted"
            elif char == state:
                state = "leading"
                closed_quote = True
                continue
            if state != "'" and char == "\\" and offset < len(text):
                following = text[offset]
                if following == "\n":
                    offset += 1
                    continue
                if state == "unquoted" or following in '\\"`$':
                    offset += 1
                    value.append(following)
                    trailing = 0
                    continue
            if state == "unquoted" and char == "#" and trailing:
                raise ServiceEnvError(
                    lineno,
                    "inline '#' comments are not stripped by systemd; "
                    f'put the comment on its own line above {key}="value"',
                )
            value.append(char)
            trailing = trailing + 1 if state == "unquoted" and char in " \t\r" else 0
        if state in {"'", '"'}:
            raise ServiceEnvError(
                lineno, f'unmatched quote; write {key}="value" with matching quotes'
            )
        if trailing:
            del value[-trailing:]
        yield key, "".join(value), start, offset


def load() -> None:
    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        home = Path(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir)
        os.environ.setdefault("GLM_CONFIG_DIR", str(home / ".config/google-lm"))
    path = (
        Path(os.environ.get("GLM_CONFIG_DIR", "~/.config/google-lm")).expanduser() / "service.env"
    )
    try:
        entries = read(path)
    except ServiceEnvError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, UnicodeError):
        print(
            "service.env:0: cannot read UTF-8 configuration; check file permissions and encoding",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    for key, value in entries.items():
        if key == "GLM_ARCHIVE_PASSPHRASE" and os.getenv("GLM_BACKUP_FILE_ONLY") == "1":
            continue
        os.environ.setdefault(key, value)
