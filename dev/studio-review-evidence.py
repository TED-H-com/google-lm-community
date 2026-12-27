"""Read the two saved round-2 artifacts and their passage samples, without model calls."""

import json
import sys
from pathlib import Path

directory = Path(sys.argv[1])
summary = json.loads((directory / "round2-live-summary.json").read_text())
for name in ("originals", "reduced"):
    artifact = json.loads((directory / f"round2-live-{name}-study_guide.json").read_text())
    account = artifact["accounting"]
    units = [u for section in artifact["content"]["sections"] for u in section["units"]]
    print(
        name,
        json.dumps(
            {
                "units": len(units),
                "citations": len(artifact["citations"]),
                "sources_cited": len({c["source_id"] for c in artifact["citations"]}),
                "first_attempt_refs": account["verified_refs_first_attempt"],
                "repaired_refs": account["verified_refs_after_repair"],
                "unverified_units": account["unverified_units"],
                "reserved_tokens": account["budget_tokens"],
                "reported_usage": account["input_tokens"] + account["output_tokens"],
                "calls": summary[name]["total_calls"],
            }
        ),
    )
for index, sample in enumerate(summary["quote_samples"], 1):
    start = sample["char_start"] - sample["chunk_char_start"]
    end = sample["char_end"] - sample["chunk_char_start"]
    assert sample["full_passage"][start:end] == sample["narrowed_quote"], sample
    print(
        f"\nSample {index}: {sample['run']} marker {sample['marker']} "
        f"range {sample['char_start']}:{sample['char_end']} — exact code-point slice"
    )
    print("QUOTE:", sample["narrowed_quote"])
    print("PASSAGE:", sample["full_passage"])
print(f"\n{len(summary['quote_samples'])} saved quote ranges match saved source passages")
