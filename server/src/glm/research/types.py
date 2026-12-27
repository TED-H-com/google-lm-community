"""The selected sources and storage notebook are independent choices."""

from typing import Literal

from pydantic import Field

from glm.answer.types import Thread
from glm.dto import RequestBody
from glm.research.scope import Selection as Selection


class ResearchThread(Thread):
    selection: Selection


class CreateResearch(RequestBody):
    title: str = Field(min_length=1, max_length=400)
    selection: Selection = Field(default_factory=Selection)


class ResearchAsk(Selection):
    question: str = Field(min_length=1, max_length=16000, pattern=r"\S")
    model: str | None = Field(default=None, max_length=256)

    def selection(self) -> Selection:
        return Selection.model_validate(self.model_dump(include=set(Selection.model_fields)))


class PriorTurn(RequestBody):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=16000)


class StatelessAsk(ResearchAsk):
    stream: bool = True
    history: list[PriorTurn] = Field(default_factory=list, max_length=20)


class ResearchSend(RequestBody):
    content: str = Field(min_length=1, max_length=16000, pattern=r"\S")
    model: str | None = Field(default=None, max_length=256)
    selection: Selection | None = None
    stream: bool = True
