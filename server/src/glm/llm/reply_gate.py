"""A start line for replies from the claude command-line runner.

Measured with claude 2.1.311: when the model answers without thinking first, the first token of its
text is often noise ("@@", a stray character, a leaked tag or a line of leaked reasoning), and now
and then the whole reply is a few words of nonsense. Asking for one fixed line at the start of every
reply moves the noise in front of that line, where it can be cut off, and makes a reply that never
gets going recognisable while nothing has been shown to the reader.

The line is written as a self-closing tag on purpose. With an opening tag, a fast model ended three
or four short replies in twelve with a closing tag of its own; with this form, none in thirty-six
(titles, search plans and answers).
"""

import re

MARK = "<glm-reply/>"
# The wording that was measured: every reply began with the line, at low effort too.
RULE = (
    "How to start\n"
    f"The first line of your reply is exactly {MARK} and nothing else; what you write for the "
    "reader begins on the next line. The application discards everything up to that line."
)
# The start line is the first place where the marker ends a line. Whatever precedes it, on earlier
# lines or glued to it, is the noise this gate exists for. A mention of the marker inside a
# sentence does not end a line and is not taken for it.
_LINE = re.compile(r"<glm-reply\s*/?>[ \t]*\r?\n")
_LINE_ONLY = re.compile(r"<glm-reply\s*/?>\s*\Z")
# Text held while waiting for the start line. A reply that goes on past this without one is shown
# as it is: a model that ignores the rule but answers is better shown than withheld.
HOLD = 400
# A reply that ends without a start line and is shorter than this never got going.
SHORT = 200


class ReplyGate:
    """Holds the start of a reply until its start line has passed and real text follows."""

    def __init__(self) -> None:
        self._held = ""
        self._started = False
        self.open = False

    def block(self, kind: str) -> None:
        """A content block starts. Text written before a thinking block is not part of the reply."""
        if kind == "thinking" and not self._started and not self.open:
            self._held = ""

    def feed(self, text: str) -> str:
        """Take a piece of text; return what may be shown now."""
        if self.open and self._started:
            return text
        self._held += text
        if self.open:
            # HOLD released an unmarked reply. A late start line is still protocol,
            # not reader text; preserve already shown content and remove only the line.
            found = _LINE.search(self._held)
            if found:
                self._started = True
                return self._show(self._held[: found.start()] + self._held[found.end() :])
            if self._pending_line():
                start = self._held.rfind("<")
                visible, self._held = self._held[:start], self._held[start:]
                return visible
            return self._show(self._held)
        if not self._started:
            found = _LINE.search(self._held)
            if found:
                self._held, self._started = self._held[found.end() :], True
            elif len(self._held) > HOLD and not self._pending_line():
                return self._show(self._held)
            else:
                return ""
        text = self._held.lstrip()
        return self._show(text) if text else ""

    def close(self) -> tuple[str, bool]:
        """The stream ended: what is still held, and whether the reply is malformed.

        Malformed means nothing has been shown and what there is does not amount to a reply: a start
        line with nothing after it, or a short text without one.
        """
        if self.open:
            tail, self._held = self._held, ""
            return _LINE_ONLY.sub("", tail), False
        text, self._held = self._held, ""
        if self._started or _LINE_ONLY.search(text):
            return "", True
        return text, len(text.strip()) < SHORT

    def _pending_line(self) -> bool:
        """Do not split a possible protocol line at the fallback boundary."""
        start = self._held.rfind("<")
        if start < 0:
            return False
        tail = self._held[start:]
        # Bound even a malformed line with indefinitely many spaces.
        return len(tail) <= HOLD and (
            "<glm-reply".startswith(tail)
            or re.fullmatch(r"<glm-reply[ \t]*/?>?[ \t]*\r?", tail) is not None
        )

    def _show(self, text: str) -> str:
        self._held, self.open = "", True
        return text
