"""Versioned gold quotes, never chunk identifiers or precomputed offsets."""

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from glm.ingest.extract import extract


class EvaluationSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")
    eval_root: Path | None = None


def root() -> Path:
    configured = EvaluationSettings().eval_root
    if configured:
        return configured.expanduser().resolve()
    for parent in (*Path.cwd().resolve().parents, Path.cwd(), *Path(__file__).resolve().parents):
        if (parent / "eval/corpus/manifest.json").is_file():
            return parent / "eval"
    raise ValueError("Set GLM_EVAL_ROOT to a checkout's eval directory")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Document(Record):
    id: str
    path: str
    title: str
    language: Literal["en", "zh-Hant", "mixed"]
    provenance: Literal["original", "derived"]
    kind: str


class Evidence(Record):
    document: str
    quote: str = Field(min_length=1)


class Fact(Record):
    accept: list[str] = Field(min_length=1)


class PreviousTurn(Record):
    question: str
    answer: str


class Question(Record):
    id: str
    question: str = Field(min_length=1)
    language: Literal["en", "zh-Hant", "zh-Hans", "mixed"]
    category: str
    answerable: bool
    evidence: list[Evidence]
    facts: list[Fact]
    translation: str | None = None
    previous_turn: PreviousTurn | None = None
    absence_probes: list[str] = Field(default_factory=list)
    derived_claims: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self) -> "Question":
        if self.answerable != bool(self.evidence) or self.answerable != bool(self.facts):
            raise ValueError("Answerable questions require both evidence and facts")
        if self.category.startswith("cross-") and not self.translation:
            raise ValueError("Cross-language questions require a gold translation")
        if not self.answerable and not (self.absence_probes or self.derived_claims):
            raise ValueError("Unanswerable questions require explicit negative probes")
        if any(not alias.strip() for fact in self.facts for alias in fact.accept):
            raise ValueError("Empty fact alias")
        return self


class CorpusError(ValueError):
    pass


class Dataset:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or root()
        self.documents = [
            Document.model_validate(d)
            for d in json.loads((self.directory / "corpus/manifest.json").read_text())
        ]
        self.questions = [
            Question.model_validate_json(p.read_text())
            for p in sorted((self.directory / "questions").glob("*.json"))
        ]
        if len({d.id for d in self.documents}) != len(self.documents):
            raise CorpusError("Duplicate document ID")
        if len({q.id for q in self.questions}) != len(self.questions):
            raise CorpusError("Duplicate question ID")
        if not self.documents or not self.questions:
            raise CorpusError("Empty dataset")

    def path(self, doc: Document) -> Path:
        parent = (self.directory / "corpus").resolve()
        result = (parent / doc.path).resolve()
        if result.parent != parent:
            raise CorpusError(f"Invalid corpus path: {doc.id}")
        return result

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for doc in self.documents:
            digest.update(doc.model_dump_json().encode())
            digest.update(self.path(doc).read_bytes())
        for q in self.questions:
            digest.update(q.model_dump_json().encode())
        return digest.hexdigest()

    def extracted(self) -> dict[str, str]:
        return {
            d.id: extract(self.path(d).read_bytes(), filename=d.path).text for d in self.documents
        }

    def check(self, texts: dict[str, str] | None = None) -> dict[str, int]:
        from glm.evaluate.scoring import contains_fact

        texts = texts if texts is not None else self.extracted()
        documents = {d.id: d for d in self.documents}
        original = "\n".join(
            t for key, t in texts.items() if documents[key].provenance == "original"
        )
        derived = "\n".join(t for key, t in texts.items() if documents[key].provenance == "derived")
        for q in self.questions:
            gold = []
            for e in q.evidence:
                if e.document not in texts:
                    raise CorpusError(f"{q.id}: missing document {e.document}")
                count = texts[e.document].count(e.quote)
                if count != 1:
                    raise CorpusError(f"{q.id}: gold quote occurs {count} times in {e.document}")
                if documents[e.document].provenance != "original":
                    raise CorpusError(f"{q.id}: gold evidence is derived")
                gold.append(e.quote)
            for fact in q.facts:
                if not any(contains_fact("\n".join(gold), a) for a in fact.accept):
                    raise CorpusError(f"{q.id}: no fact spelling in gold evidence: {fact.accept}")
            for probe in q.absence_probes:
                if contains_fact(original + "\n" + derived, probe):
                    raise CorpusError(f"{q.id}: unanswerable probe exists: {probe}")
            for claim in q.derived_claims:
                if contains_fact(original, claim) or not contains_fact(derived, claim):
                    raise CorpusError(
                        f"{q.id}: derived-only claim is absent or has original support"
                    )
        return {"documents": len(texts), "questions": len(self.questions)}

    def select(self, sample: int | None = None, category: str | None = None) -> list[Question]:
        """Stable round-robin stratification; no first-N category bias."""
        allowed = (
            {c.strip() for c in category.split(",") if c.strip()} if category is not None else None
        )
        groups: dict[str, list[Question]] = {}
        for q in self.questions:
            if allowed is None or q.category in allowed:
                groups.setdefault(q.category, []).append(q)
        if not groups:
            raise ValueError(f"No questions in category {category}")
        ordered = [
            values[i]
            for i in range(max(map(len, groups.values())))
            for values in groups.values()
            if i < len(values)
        ]
        return ordered[:sample] if sample is not None else ordered

    def language_pair(self, q: Question) -> str:
        docs = {d.id: d for d in self.documents}
        targets = {docs[e.document].language for e in q.evidence if e.document in docs}
        if not targets:
            target = "derived" if q.derived_claims else "none"
        elif len(targets) == 1:
            target = next(iter(targets))
        else:
            target = "mixed"
        return f"{q.language}->{target}"

    def subset(self, document_ids: set[str] | list[str]) -> "Dataset":
        keep = set(document_ids)
        clone = object.__new__(Dataset)
        clone.directory = self.directory
        clone.documents = [d for d in self.documents if d.id in keep]
        if len(clone.documents) != len(keep):
            missing = sorted(keep - {d.id for d in clone.documents})
            raise CorpusError(f"Unknown subset documents: {missing}")
        clone.questions = [
            q for q in self.questions if q.evidence and all(e.document in keep for e in q.evidence)
        ]
        if not clone.documents or not clone.questions:
            raise CorpusError("Empty dataset subset")
        return clone
