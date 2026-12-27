"""One shared plan and a federated context for the existing answer lifecycle."""

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from glm.answer.kinds import CitedMarkdown, chinese
from glm.answer.service import Answers, Prepared, pack
from glm.answer.types import Message, MessageRequest
from glm.api.errors import APIError
from glm.api.problems import public_problem
from glm.api.sse import Event
from glm.db.sql import transaction
from glm.llm.base import Turn
from glm.research.types import ResearchSend, Selection
from glm.retrieve import federated
from glm.retrieve.planning import SearchPlan
from glm.retrieve.types import Hit, SearchRequest
from glm.store import research


class ResearchMarkdown(CitedMarkdown):
    def finish(self, message: Message) -> list[str]:
        if not self.passages:
            message.content = (
                "所選筆記本中找不到可引用的段落。"
                if chinese(self.question)
                else "No passages were available to cite in the selected notebooks."
            )
            message.evidence = "none"
            message.gap_code = "insufficient_evidence"
            return []
        return super().finish(message)


@dataclass
class ResearchTurn:
    selection: Selection
    readable: dict[str, str | None]
    deadline: float
    unchecked: int
    on_search: Callable[[str], None] | None

    async def plan(
        self,
        answers: Answers,
        question: str,
        history: list[Turn],
        on_start: Callable[[], Awaitable[None]] | None,
    ) -> SearchPlan:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return SearchPlan(query=question, status="fallback", reason="planning_timeout")
        # Planning is optional. Keep up to one notebook timeout for raw-query
        # fallback even if authority checks consumed most of the request budget.
        reserve = min(federated.NOTEBOOK_DEADLINE_SECONDS, remaining / 2)
        try:
            async with asyncio.timeout(remaining - reserve):
                return await answers.planner.plan(
                    "",
                    SearchRequest(query=question),
                    history,
                    {},
                    federated=True,
                    on_start=on_start,
                )
        except TimeoutError:
            return SearchPlan(query=question, status="fallback", reason="planning_timeout")

    async def context(
        self, answers: Answers, plan: SearchPlan
    ) -> tuple[str, list[Hit], dict[str, Any]]:
        result = await federated.execute_federated_search(
            answers,
            federated.FederatedSearchRequest(query=plan.query, **self.selection.model_dump()),
            readable_slugs=self.readable,
            unchecked=self.unchecked,
            deadline=self.deadline,
            queries=plan.queries,
            read_tokens={s: t for s, t in self.readable.items() if t},
            on_search=self.on_search,
        )
        coverage = result.model_dump(include={"notebooks", "partial", "unchecked", "fusion"})
        chosen = pack([item.hit for item in result.items], answers.settings.answer_context_tokens)
        return "retrieval", chosen, {"coverage": coverage, "queries": plan.queries}


async def prepare(
    answers: Answers,
    body: ResearchSend,
    *,
    storage: str = "",
    thread_id: str = "",
    readable: dict[str, str | None] | None = None,
    history: list[Turn] | None = None,
    deadline: float | None = None,
    unchecked: int = 0,
    on_search: Callable[[str], None] | None = None,
) -> Prepared:
    """Only owner routes and local CLI commands may supply a storage notebook."""
    if deadline is None:
        deadline = time.monotonic() + federated.REQUEST_BUDGET_SECONDS
    selection = body.selection
    if storage or thread_id:
        if not (storage and thread_id) or readable is not None or history is not None:
            raise ValueError("Stored research requires owner authority and local history")
        async with answers.registry.connection(storage) as conn, transaction(conn):
            thread = await research.get(conn, thread_id)
            await research.ensure_idle(conn, thread_id)
            selection = selection or thread.selection
    selection = selection or Selection()
    entries = await answers.registry.entries() if selection.notebooks is None else {}
    if readable is None:
        # Missing owner-selected slugs are explicit coverage failures, including
        # when a notebook was removed since the last turn.
        readable = {s: None for s in selection.notebooks or entries}
    elif selection.notebooks:
        requested = set(selection.notebooks)
        unchecked = max(unchecked, len(requested.difference(readable)))
        readable = {s: t for s, t in readable.items() if s in requested}
    if not readable:
        raise APIError(
            403, "insufficient_scope", "No readable notebook selected / 未選取可讀取的筆記本"
        )
    if (
        selection.notebooks is None
        and selection.scope == "default"
        and all(federated.on_request(s, entries) for s in readable)
    ):
        raise APIError(
            422,
            "validation_error",
            "Select notebooks explicitly or use all scope / 請指定筆記本或選擇全部範圍",
        )
    name, profile = await answers.profiles.resolve(body.model, {})
    return Prepared(
        storage,
        thread_id,
        MessageRequest(
            content=body.content, model=body.model, context_mode="retrieval", stream=body.stream
        ),
        name,
        profile,
        {},
        history=history,
        auto_title=False,
        kind=ResearchMarkdown,
        research=ResearchTurn(selection, readable, deadline, unchecked, on_search),
    )


async def events(answers: Answers, prepared: Prepared) -> AsyncGenerator[Event, None]:
    """After SSE headers, even a race to open a thread needs a terminal frame."""
    try:
        async with aclosing(answers.events(prepared)) as stream:
            async for event in stream:
                yield event
    except Exception as exc:
        problem = public_problem(exc)
        yield Event("error", problem.model_dump(mode="json"))


async def answer(answers: Answers, prepared: Prepared) -> Message:
    return (await answers.answer(prepared, raise_on_error=True)).assistant_message
