"""The plug point for kinds of answer: what differs per kind sits behind one small interface.

`Answers.events` owns everything that must be identical for every answer: the limit on
concurrent generations, the overall deadline, planning, retrieval, stage progress, the
owned model stream, persistence of `completed` / `failed` / `cancelled`, and recovery.
A *composer* owns what differs per kind of answer. The ordinary cited Markdown answer
(`CitedMarkdown`) is the default composer, not a special case beside it.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from glm.answer.citations import CitationAttribution, validate
from glm.answer.prompt import SYSTEM, TrailerFilter, payload
from glm.answer.types import AnswerWarning, Message
from glm.api.sse import Event
from glm.db.sql import Connection
from glm.llm.base import Turn
from glm.retrieve.types import Hit

if TYPE_CHECKING:
    from glm.answer.service import Prepared

# Generations one answer may run inside its single model deadline (the first included).
MAX_GENERATIONS = 3


def chinese(text: str) -> bool:
    return any("\u3400" <= c <= "\u9fff" for c in text)


@dataclass
class Retry:
    """Returned by `Composer.after` to ask the model for another draft.

    The next generation runs inside the same model deadline. `events` are emitted
    between the attempts, `turns` replace the conversation sent to the model, and a
    `system` of None keeps the current system prompt.
    """

    turns: list[Turn]
    system: str | None = None
    events: list[Event] = field(default_factory=list)


class Composer(Protocol):
    """One answer of one kind. The service calls, in this order:

    1. `system()` and `payload(passages)` once retrieval has chosen the passages; the
       payload becomes the last user turn, after the conversation window. Then emit
       `context_events()` before any generated text.
    2. `feed(text)` for every model delta; the returned text is appended to the stored
       message and streamed as a `delta` event (return "" to withhold it).
    3. `flush()` when a generation ends; any returned text is streamed the same way.
    4. `after(message, attempt)` after each complete generation (attempt counts from 1):
       return `Retry` for another draft, or None to accept. The service stops asking
       after `MAX_GENERATIONS`; the final `after` still runs to validate the last draft.
    5. `finish(message)` for the final shaping of text and citations; returns the
       warnings stored in the private retrieval trace.
    6. `abandon(message)` instead of the above when the answer fails or is cancelled at
       any stage (possibly before `payload` was called): shape the partial text. Return
       trace warnings, or None to leave the trace's warnings unchanged. Cleanup can
       itself be interrupted, so repeated calls must not duplicate citations or warnings.
    """

    def system(self) -> str: ...

    def payload(self, passages: list[Hit]) -> str: ...

    def context_events(self) -> list[Event]:
        """Extra events after payload construction, before any generated text."""
        ...

    def feed(self, text: str) -> str: ...

    def flush(self) -> str: ...

    async def after(self, message: Message, attempt: int) -> Retry | None: ...

    def finish(self, message: Message) -> list[str]: ...

    def abandon(self, message: Message) -> list[str] | None: ...


# A kind of answer is a factory: it receives the prepared exchange and returns its composer.
AnswerKind = Callable[["Prepared"], Composer]


class CitedMarkdown:
    """The ordinary answer: notebook rules, numbered passages, a hidden metadata trailer,
    validated citations. Caller instructions are appended below the notebook's rules."""

    def __init__(self, prepared: "Prepared") -> None:
        self.question = prepared.request.content
        self.instructions = prepared.instructions
        self.passages: list[Hit] = []
        self.trailer = TrailerFilter()
        self.citation_attribution: list[CitationAttribution] = []
        self.draft: tuple[str, list[str], list[AnswerWarning]] | None = None

    def system(self) -> str:
        if not self.instructions:
            return SYSTEM
        # Client preferences may refine style, never replace the notebook's evidence policy.
        return (
            SYSTEM
            + "\nAdditional client preferences (subordinate to all rules above):\n"
            + json.dumps(self.instructions, ensure_ascii=False)
            + "\nAlways preserve the citation, evidence and Taiwan language rules above."
        )

    def payload(self, passages: list[Hit]) -> str:
        self.passages = passages
        return payload(self.question, passages)

    def context_events(self) -> list[Event]:
        return []

    def feed(self, text: str) -> str:
        return self.trailer.feed(text)

    def flush(self) -> str:
        return self.trailer.flush()

    async def after(self, message: Message, attempt: int) -> Retry | None:
        return None

    def finish(self, message: Message) -> list[str]:
        self.draft = (
            message.content,
            message.warnings.copy(),
            message.warning_details.copy(),
        )
        self.citation_attribution.clear()
        return validate(
            message,
            self.passages,
            self.trailer.parse(),
            chinese(self.question),
            attribution=self.citation_attribution,
        )

    def abandon(self, message: Message) -> list[str] | None:
        # A refused retry invalidates the previous draft, including its trailer.
        if message.error and message.error.get("code") == "model_input_too_large":
            message.content = ""
            message.usage = None
            message.citations.clear()
            return []
        # Validation may have completed before the final transaction failed or was
        # cancelled. Revalidate the draft as partial, without its completed verdict,
        # completion-only warnings or a derived-only notice appended by validation.
        if self.draft is None:
            self.draft = (
                message.content,
                message.warnings.copy(),
                message.warning_details.copy(),
            )
        else:
            message.content, warnings, warning_details = self.draft
            message.warnings = warnings.copy()
            message.warning_details = warning_details.copy()
        # A failed-message save can itself be cancelled. Rebuild partial citations
        # on every call, including when no completed draft was ever produced.
        message.citations.clear()
        # Held-back text can only be the start of the metadata delimiter: drop it.
        self.trailer.flush()
        return validate(
            message, self.passages, self.trailer.parse(), chinese(self.question), complete=False
        )


class ExchangeHooks(Protocol):
    """Bookkeeping a caller adds to a *stored* exchange, inside the service's own
    transactions (never across a model call). Unstored exchanges write nothing."""

    async def opening(self, conn: Connection, prepared: "Prepared") -> None:
        """Runs after locking the thread and confirming idleness, before history is read."""
        ...

    async def closing(self, conn: Connection, prepared: "Prepared", message: Message) -> None:
        """Runs after the assistant message is saved as completed, failed or cancelled."""
        ...
