"""Studio's deterministic structured-output adapter for the existing fake profile."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncGenerator

from glm.embed import estimate_tokens
from glm.llm.base import Delta, Final, ModelError, Options, Turn, Usage
from glm.llm.fake import FakeModel

_FACT_SENTENCE = re.compile(r"(?:Dr\.|Mr\.|Ms\.|vs\.|\d+\.\d+|[^.!?。！？\n])+[.!?。！？]?")
_FACT_SIGNAL = re.compile(
    r"(\d+(?:\.\d+)?%?|\b(?:19|20)\d{2}\b|\b[A-Z][A-Za-z0-9_-]{2,}\b"
    r"|定義|是指|means|is defined as|:=)"
)


def _extract_dense_text(texts: list[str], max_chars: int) -> str:
    scored: list[tuple[int, int, str]] = []
    idx = 0
    for raw in texts:
        for match in _FACT_SENTENCE.finditer(raw):
            sent = match.group(0).strip()
            if not sent:
                continue
            signals = len(_FACT_SIGNAL.findall(sent))
            scored.append((signals, -idx, sent))
            idx += 1
    if not scored:
        joined = " ".join(t.strip() for t in texts if t.strip())
        return joined[:max_chars]
    # Keep high-signal sentences (numbers, dates, names, definitions) in original order,
    # spanning both the start and end of the bucket.
    by_signal = sorted(scored, key=lambda item: (item[0], item[1]), reverse=True)
    limit = max(2, max_chars // 105)
    picked = list(by_signal[:limit])
    max_sig = by_signal[0][0]
    last_high = next((item for item in reversed(scored) if item[0] == max_sig), None)
    if last_high is not None and last_high not in picked:
        picked[-1] = last_high
    top_indices = {-neg_i for _, neg_i, _ in picked}
    chosen: list[str] = []
    used = 0
    for _, neg_i, sent in sorted(scored, key=lambda item: -item[1]):
        if -neg_i not in top_indices and chosen:
            continue
        if used + len(sent) > max_chars and chosen:
            break
        piece = sent[:max_chars]
        chosen.append(piece)
        used += len(piece) + 1
        if used >= max_chars:
            break
    return " ".join(chosen)


def _select_evidence(evidence: list[dict], instruction: str, max_units: int = 12) -> list[dict]:
    if len(evidence) <= 4:
        return evidence
    guides = [p for p in evidence if "refs" in p and "marker" not in p]
    originals = [p for p in evidence if "marker" in p]
    seed = int(hashlib.sha256(instruction.encode()).hexdigest()[:8], 16)
    if guides and originals:
        g_quota = max(2, min(len(guides), max_units - min(3, len(originals))))
        o_quota = max(1, min(len(originals), max_units - g_quota))
        g_pick = [
            guides[((i * len(guides)) // g_quota + seed) % len(guides)] for i in range(g_quota)
        ]
        o_pick = [
            originals[((i * len(originals)) // o_quota + seed) % len(originals)]
            for i in range(o_quota)
        ]
        return g_pick + o_pick
    count = min(len(evidence), max_units)
    offset = seed % max(1, len(evidence) // count)
    return [evidence[(offset + (i * len(evidence)) // count) % len(evidence)] for i in range(count)]


class StudioFake(FakeModel):
    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        self.calls.append((system, turns))
        data = json.loads(turns[-1].content)
        evidence: list[dict] = data["evidence"]
        units = []
        quote_by_marker: dict[int, str] = {}
        for p in evidence:
            if isinstance(p.get("quotes"), list):
                for q_obj in p["quotes"]:
                    if (
                        isinstance(q_obj, dict)
                        and isinstance(q_obj.get("marker"), int)
                        and isinstance(q_obj.get("quote"), str)
                    ):
                        quote_by_marker.setdefault(q_obj["marker"], q_obj["quote"])
            for r in p.get("refs", [p.get("marker")]):
                if (
                    isinstance(r, int)
                    and r not in quote_by_marker
                    and isinstance(p.get("text"), str)
                ):
                    p_txt = p["text"]
                    m_first = _FACT_SENTENCE.search(p_txt)
                    is_guide_item = "refs" in p and "marker" not in p
                    quote_by_marker[r] = (
                        (m_first.group(0).strip() if m_first else p_txt[:200])
                        if is_guide_item or len(p_txt) > 240
                        else p_txt
                    )

        def _build_quotes(refs: list[int], unit_text: str, source_texts: list[str]) -> list[dict]:
            out_quotes: list[dict] = []
            sents = [
                m.group(0).strip() for m in _FACT_SENTENCE.finditer(unit_text) if m.group(0).strip()
            ]
            for r in refs:
                matched_q: str | None = None
                for st in source_texts:
                    if unit_text in st:
                        matched_q = unit_text
                        break
                    for s in sents:
                        if s in st:
                            matched_q = s
                            break
                    if matched_q:
                        break
                if not matched_q:
                    matched_q = quote_by_marker.get(r, unit_text[:200])
                out_quotes.append({"marker": r, "quote": matched_q})
            return out_quotes

        if "derived source guide" in data["instruction"]:
            ctx = data.get("context_data") or {}
            requested_units = max(2, int(ctx.get("target_units") or 4))
            target_tokens = max(160, int(ctx.get("target_tokens") or 600))
            max_chars = max(100, min(220, (target_tokens * 2) // requested_units))
            if requested_units <= len(evidence):
                pool = [
                    (p["text"], [r for r in p.get("refs", [p.get("marker")]) if r is not None])
                    for p in evidence
                ]
            else:
                pool = []
                for p in evidence:
                    p_refs = [r for r in p.get("refs", [p.get("marker")]) if r is not None]
                    p_sents = [
                        s.strip()
                        for s in re.split(
                            r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bvs)(?<=[.!?。！？])\s+|\n+",
                            p["text"],
                        )
                        if s.strip()
                    ]
                    for s in p_sents or [p["text"].strip()]:
                        pool.append((s, p_refs))
            target_units = max(1, min(len(pool), requested_units))
            seen_texts: set[str] = set()
            for b in range(target_units):
                start = (b * len(pool)) // target_units
                end = max(start + 1, ((b + 1) * len(pool)) // target_units)
                bucket = pool[start:end]
                bucket_texts = [s for s, _ in bucket]
                text = _extract_dense_text(bucket_texts, max_chars)
                if text in seen_texts:
                    for s, _ in bucket:
                        if s[:max_chars] not in seen_texts:
                            text = s[:max_chars]
                            break
                seen_texts.add(text)
                refs: list[int] = []
                unit_quotes: list[dict] = []
                for s, b_refs in bucket:
                    s_sents = [
                        m.group(0).strip() for m in _FACT_SENTENCE.finditer(s) if m.group(0).strip()
                    ]
                    matched_s = next((st for st in s_sents if st in text), None)
                    if matched_s is None and s.strip() in text:
                        matched_s = s.strip()
                    if matched_s and b_refs:
                        r0 = b_refs[0]
                        if r0 not in refs:
                            refs.append(r0)
                            unit_quotes.append({"marker": r0, "quote": matched_s})
                if not refs:
                    for _, b_refs in bucket:
                        for r in b_refs:
                            if r not in refs:
                                refs.append(r)
                    refs = refs[:1]
                    unit_quotes = _build_quotes(refs, text, bucket_texts)
                kept_refs = refs[:8]
                units.append(
                    {
                        "text": text,
                        "refs": kept_refs,
                        "quotes": unit_quotes[:8],
                    }
                )
        else:
            unit_cap = (
                4 if data["view"] == "audio" or "outline" in data["instruction"].lower() else 12
            )
            selected = _select_evidence(
                evidence,
                data["instruction"] + json.dumps(data.get("context_data") or {}, sort_keys=True),
                max_units=unit_cap,
            )
            for i, p in enumerate(selected):
                raw_p_text = p["text"]
                is_guide_item = "refs" in p and "marker" not in p
                if is_guide_item:
                    m_sent = _FACT_SENTENCE.search(raw_p_text)
                    text = m_sent.group(0).strip() if m_sent else raw_p_text[:240]
                    refs = [int(p["refs"][0])] if p.get("refs") else []
                    u_quotes = [{"marker": refs[0], "quote": text}] if refs else []
                else:
                    text = raw_p_text
                    if len(text) > 360:
                        text = _extract_dense_text([text], 360)
                    refs = [r for r in p.get("refs", [p.get("marker")]) if r is not None]
                    u_quotes = (
                        p["quotes"]
                        if isinstance(p.get("quotes"), list) and p["quotes"]
                        else _build_quotes(refs, text, [raw_p_text])
                    )
                unit: dict = {"text": text, "refs": refs, "quotes": u_quotes}
                kind = data["view"]
                if kind in {"faq", "flashcards", "quiz"}:
                    unit["question"] = (
                        "這段來源說明什麼？"
                        if data["language"] == "zh-Hant"
                        else "What does this passage establish?"
                    )
                if kind == "quiz":
                    unit.update(
                        choices=[
                            text,
                            "來源未支持的選項"
                            if data["language"] == "zh-Hant"
                            else "An unsupported alternative",
                        ],
                        correct=0,
                    )
                if kind == "timeline":
                    year_match = re.search(r"(19\d\d|20\d\d)", text)
                    unit["date"] = year_match.group(1) if year_match else "unknown"
                if kind == "comparison":
                    unit.update(
                        subject=(data["parameters"].get("things") or ["Source"])[0],
                        dimension=(data["parameters"].get("dimensions") or ["Evidence"])[0],
                    )
                if kind == "mind_map":
                    unit["children"] = [{"text": text, "refs": refs, "quotes": u_quotes}]
                if kind == "audio":
                    unit["speaker"] = i % 2 + 1
                units.append(unit)
        if data["view"] == "audio" and len(units) == 1:
            units.append({**units[0], "speaker": 2})
        if self.behavior == "invalid":
            units.append({"text": "Unsupported statement", "refs": [999999]})
        if self.behavior == "uncited":
            for unit in units:
                unit["refs"] = []
        if self.behavior == "script_invalid" and not data.get("repair"):
            for unit in units:
                unit["speaker"] = "Host"
        response = json.dumps({"units": units}, ensure_ascii=False)
        if self.behavior == "error":
            raise ModelError("fake_error", "Deterministic Studio generation failure")
        if self.delay:
            await asyncio.sleep(self.delay)
        in_tokens = max(100, estimate_tokens(system + turns[-1].content))
        out_tokens = max(1, estimate_tokens(response))
        yield Delta(response)
        yield Final(response, "end_turn", Usage(input_tokens=in_tokens, output_tokens=out_tokens))
