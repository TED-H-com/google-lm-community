"""Deterministic lexical fixture model, intentionally not a semantic model."""

import asyncio
import json
import re
from collections.abc import AsyncGenerator

from glm.llm.base import Delta, Final, ImageInput, ModelError, Options, Turn, Usage
from glm.retrieve.text import terms


class FakeModel:
    def __init__(
        self, behavior: str = "normal", delay: float = 0, translations: dict[str, str] | None = None
    ) -> None:
        self.behavior, self.delay = behavior, delay
        self.translations = translations or {}
        self.cancelled = False
        self.calls: list[tuple[str, list[Turn]]] = []

    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        self.calls.append((system, turns))
        if system.startswith("Reply only with OK"):
            yield Delta("OK")
            yield Final("OK", "end_turn")
            return
        data = json.loads(turns[-1].content)
        if system.startswith("Plan a search"):
            from glm.retrieve.planning import chinese, protected

            question = data["question"]
            previous = next(
                (t["content"] for t in reversed(data["conversation"]) if t["role"] == "user"), ""
            )
            query = (
                previous + " " + question
                if previous and re.search(r"那它|它的|\b(?:it|its|that)\b", question, re.I)
                else question
            )
            translation = self.translations.get(query) or self.translations.get(question)
            if translation is None:
                translation = "Notebook question: " if chinese(query) else "筆記本問題："
                translation += " ".join(sorted(protected(query)))
            response = json.dumps({"query": query, "translation": translation}, ensure_ascii=False)
        elif system.startswith("Rewrite"):
            response = data["previous_question"] + " " + data["question"]
        elif system.startswith("Title"):
            response = data["question"][:60]
        else:
            question = data["question"]
            words = {w.lower() for w in terms(question)}
            scored = [
                (
                    len(
                        words
                        & {
                            w.lower()
                            for w in terms(
                                p["citation_target"]
                                + " "
                                + (
                                    p["table_header"].get("text", "")
                                    if isinstance(p.get("table_header"), dict)
                                    else str(p.get("table_header") or "")
                                )
                            )
                        }
                    ),
                    p,
                )
                for p in data["passages"]
            ]
            scored.sort(key=lambda pair: pair[0], reverse=True)
            chosen = [p for score, p in scored[:2] if score >= 1]
            chinese = any("\u3400" <= c <= "\u9fff" for c in question)
            response = "\n".join(f"{p['citation_target']} [{p['marker']}]" for p in chosen)
            if not chosen:
                response = (
                    "來源中沒有這個問題的答案。"
                    if chinese
                    else "The sources do not contain the answer to this question."
                )
            if self.behavior == "invalid":
                response += " Unsupported [999]."
            if self.behavior == "uncited":
                response = re.sub(r"\[\d+\]", "", response)
            response += (
                "\n<glm-meta>"
                + json.dumps(
                    {
                        "evidence": "grounded" if chosen else "none",
                        "gap": None,
                        "quotes": [
                            {"marker": p["marker"], "quote": sentence.group()}
                            for p in chosen
                            for sentence in re.finditer(
                                r"[^。！？.!?\n]+[。！？.!?]?", p["citation_target"]
                            )
                        ],
                        "suggestions": [
                            "還有哪些限制？" if chinese else "What are the limitations?"
                        ],
                    },
                    ensure_ascii=False,
                )
                + "</glm-meta>"
            )
        try:
            for start in range(0, len(response), 9):
                if self.delay:
                    await asyncio.sleep(self.delay)
                if self.behavior == "error" and start >= 18:
                    raise ModelError("fake_error", "Deterministic failure during generation")
                yield Delta(response[start : start + 9])
            yield Final(
                response, "end_turn", Usage(input_tokens=100, output_tokens=len(response) // 4)
            )
        except (asyncio.CancelledError, GeneratorExit):
            self.cancelled = True
            raise

    vision_script: list[str | Exception] | dict[int, str | Exception] | None = None
    vision_calls: list[dict[str, object]] = []
    _vision_counter: int = 0

    @classmethod
    def reset_vision(
        cls,
        script: list[str | Exception] | dict[int, str | Exception] | None = None,
    ) -> None:
        cls.vision_script = script
        cls.vision_calls = []
        cls._vision_counter = 0

    async def read_images(
        self,
        prompt: str,
        images: list[ImageInput],
        options: Options,
        *,
        system: str = "",
    ) -> str:
        type(self)._vision_counter += 1
        call_index = type(self)._vision_counter
        type(self).vision_calls.append(
            {
                "call_index": call_index,
                "system": system,
                "prompt": prompt,
                "images": images,
                "options": options,
                "behavior": self.behavior,
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.behavior == "error":
            raise ModelError("fake_error", "Deterministic vision failure")
        script = type(self).vision_script
        if isinstance(script, list) and script:
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if isinstance(script, dict) and call_index in script:
            item = script[call_index]
            if isinstance(item, Exception):
                raise item
            return item
        return f"Transcribed page text ({len(images[0].data) if images else 0} bytes)."
