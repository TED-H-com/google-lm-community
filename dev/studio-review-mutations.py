"""Reproduce the second take-over's negative controls; restore each file in finally.

Run from the worktree root with a disk log directory and optional case names.
No live providers are used. Run only while no other test or edit uses this worktree.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "01-reducer-cap": (
        "server/src/glm/studio/service.py",
        "ctx_limit = self.reducer_context_tokens if using_reducer else self.context_tokens",
        "ctx_limit = self.context_tokens",
        "tests/test_studio_takeover.py::test_reducer_call_rejects_evidence_that_only_fits_the_writer",
    ),
    "02-missing-text": (
        "server/src/glm/studio/registry.py",
        'return [], [], "original passage text unavailable for quote verification"',
        "return raw_refs, raw_quotes, None",
        "tests/test_studio_verification.py",
    ),
    "03-cut-output": (
        "server/src/glm/studio/service.py",
        'is_cut = stop_reason in {"max_tokens", "length", "model_context_window_exceeded"}',
        "is_cut = False",
        "tests/test_studio.py::test_finding_3_cut_continuation_mind_map_prose_json_and_retry_bound",
    ),
    "04-output-deletion": (
        "server/src/glm/store/studio.py",
        "and (json_value(payload, '$.artifact_id')=:aid",
        "and (json_value(payload, '$.artifact_id')=:aid or name=(select 'studio:'||json_value(parameters,'$.schedule_name') from artifacts where id=:aid)",
        "tests/test_studio.py::test_finding_4_and_12_schedule_deletion_id_addressing_and_all_failure_outcomes",
    ),
    "05-stale-segments": (
        "server/src/glm/store/studio.py",
        "return [by_key[k] for k in step_keys if k in by_key]",
        "return list(by_key.values())",
        "tests/test_studio.py::test_finding_5_audio_assembly_uses_only_current_script_keys_and_hash",
    ),
    "06-notice-kind": (
        "server/src/glm/studio/service.py",
        '"kind": "job",',
        '"kind": "digest",',
        "tests/test_studio_takeover.py::test_studio_notices_reach_local_channel_in_both_languages_without_replacing_digest",
    ),
    "07-feed-rotation": (
        "server/src/glm/api/routers/studio.py",
        "rotate=False, create_if_missing=True",
        "rotate=True, create_if_missing=True",
        "tests/test_studio.py::test_finding_7_feed_uniform_404_non_rotating_get_and_ready_only_audio",
    ),
    "08-underestimate": (
        "server/src/glm/studio/service.py",
        '"estimated_calls": MAX_STEP_CALLS * (2 * map_calls + section_calls),',
        '"estimated_calls": 2 * map_calls + section_calls,',
        "tests/test_studio_verification.py",
    ),
    "09-publish-lock": (
        "server/src/glm/store/studio.py",
        '    await fence(conn, job, artifact_id)\n    await execute(\n        conn,\n        """update artifacts set state=\'ready\'',
        "    await fence(conn, job, artifact_id)\n    await _purge_unreferenced_blobs(conn, ['0' * 64])\n    await execute(\n        conn,\n        \"\"\"update artifacts set state='ready'",
        "tests/test_studio.py::test_finding_9_10_and_13_publish_lock_blob_ownership_ffmpeg_and_range_head",
    ),
    "10-orphan-sweep": (
        "server/src/glm/store/studio.py",
        '"""Sweep blobs that have no owner in any table or active ingest job."""',
        '"""Sweep blobs that have no owner in any table or active ingest job."""\n    return 0',
        "tests/test_studio_takeover.py::test_blob_cleanup_discovers_owners_and_batches_deletion",
    ),
    "11-estimate-clobs": (
        "server/src/glm/store/studio.py",
        '"""Aggregate source count, chunk count, and stored token count without reading CLOBs."""',
        '"""Aggregate source count, chunk count, and stored token count without reading CLOBs."""\n    await evidence(conn, params)',
        "tests/test_studio.py::test_finding_8_and_11_worst_case_estimate_five_chapter_audio_and_stored_token_counts",
    ),
    "12-auto-pause": (
        "server/src/glm/store/studio.py",
        "failures += 1",
        "failures += 0",
        "tests/test_studio.py::test_finding_4_and_12_schedule_deletion_id_addressing_and_all_failure_outcomes",
    ),
    "13-seek-cancel": (
        "server/src/glm/api/routers/studio.py",
        "chunk = await protected(_read_slice(offset, stop))",
        "chunk = await _read_slice(offset, stop)",
        "tests/test_studio_takeover.py::test_real_disconnect_during_oracle_slice_counts_reconnects",
    ),
    "14-unspoken-ui": (
        "web/src/features/studio/Viewer.tsx",
        "disabled={Boolean(line.unverified)}",
        "disabled={false}",
        "web:tests/studio.test.tsx",
    ),
    "16-voice-coverage": (
        "server/src/glm/studio/speech.py",
        "for voice_id in lang_voices:",
        "for voice_id in lang_voices[:1]:",
        "tests/test_studio.py::test_finding_16_speech_check_all_voices_languages_elapsed_and_cli_export_links",
    ),
}


def main() -> None:
    log_dir = Path(sys.argv[1]).resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    selected = sys.argv[2:] or list(CASES)
    ledger = []
    for name in selected:
        filename, before, after, test = CASES[name]
        path = ROOT / filename
        original = path.read_text()
        if before not in original:
            raise ValueError(f"Mutation anchor missing: {name}")
        try:
            path.write_text(original.replace(before, after))
            log = log_dir / f"mutation-{name}.log"
            command = (
                [
                    "timeout",
                    "120",
                    "pnpm",
                    "--dir",
                    "web",
                    "exec",
                    "vitest",
                    "run",
                    test.removeprefix("web:"),
                ]
                if test.startswith("web:")
                else ["timeout", "300", "./dev/test.sh", test, "-s"]
            )
            with log.open("w") as output:
                result = subprocess.run(
                    command,
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=330,
                )
            lines = log.read_text().splitlines()
            failures = [
                line
                for line in lines
                if line.startswith(("E ", "FAILED ")) or "expect(element).toBeDisabled()" in line
            ]
            row = {
                "case": name,
                "command": command,
                "exit": result.returncode,
                "failures": failures,
                "last_line": lines[-1] if lines else "",
            }
            ledger.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
        finally:
            path.write_text(original)
    (log_dir / ("mutation-ledger-" + selected[0] + ".json")).write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2) + "\n"
    )
    if any(row["exit"] != 1 or not row["failures"] for row in ledger):
        raise SystemExit("A mutation survived, timed out, or failed without assertion evidence")


if __name__ == "__main__":
    main()
