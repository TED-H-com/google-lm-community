# Studio / 工作室

Open **Studio** in the notebook's right panel or navigation. Choose a format,
select sources, language and focus, then Generate. A running `glm worker` produces
the result. Every result is labeled Derived / 衍生, with citation chips opening
the exact source passage. Outputs can be exported, regenerated, scheduled, or
saved as derived notes that follow the normal ingestion/Joplin path.

Flashcards reveal their answers; quizzes check a selected answer and show its
supporting passages. Mind map branches expand/collapse. Audio chapters and
transcript lines seek the player; playback speed is adjustable. A failed or
cancelled generation can resume from saved checkpoints.

在筆記本右側面板或導覽列開啟「工作室」，選擇格式、來源、語言與重點後按「產生」。
請確認 `glm worker` 正在執行。每份產出都標示「衍生」，點選引用可查看原始段落。
記憶卡可翻看答案，測驗可檢查答案，心智圖可展開分支。點選逐字稿可跳至音檔位置。
取消或失敗後，可從已儲存的進度繼續。

## Extract a cited table / 抽取成引用表格

Choose **Extract a table**, select original sources and enter 1–12 distinct
column names, one per line, up to 80 characters each. Each enabled, ready
original in the selection gets one row. Studio checks each column against the
original passages in batches, even for a source larger than the model window.
If the full job exceeds the token budget, try fewer columns or sources.

Each populated cell links to the first verified value in passage order and
keeps its original language. Check the quote to judge whether it answers the
column. The model may miss a value, especially across passage boundaries.
**No verified value** means the source may still contain an answer.
**Incomplete** marks cells where the source had no usable passages or a batch
still contained invalid output after a retry. Resume a cancelled run to reuse
matching checkpoints. Regenerate to read the current sources into a new table.

Use JSON for the exact strings, incomplete field names and full versioned
citations. CSV includes source IDs, citation links and an **Incomplete fields**
column. It replaces tabs, line breaks and other control or formatting characters
with spaces and prefixes possible spreadsheet formulas with an apostrophe.
Markdown and saved notes preserve the table and citations. All outputs are derived.

選擇「抽取成表格」，勾選原始來源，每行填寫一個欄名，共 1 至 12 欄，名稱不可重複，
每個最多 80 字。每個已啟用且就緒的原始來源各占一列。即使單一來源超過模型的
上下文長度，工作室也會分批逐欄檢查原文。若超過工作總預算，請減少欄位或來源。

每格保留依段落順序找到的第一個可核對的原文值。請點選引用，確認內容是否符合欄位。
模型可能漏掉跨段落的值。「未取得可核對的值」不代表原文沒有答案。
「抽取未完成」表示來源沒有可用段落，或該批次重試後仍有無效結果。
取消後可從相符的檢查點繼續。選擇「重新產生」會以目前的來源建立新表格。

JSON 保留原始字串、未完成的欄名、來源版本與引用範圍。CSV 包含來源 ID、引用連結及
未完成的欄名，會將定位字元、換行、控制與格式字元改為空格，並在可能當成試算表公式的
內容前加上單引號。Markdown 與另存的筆記均保留表格及引用。所有結果均標示為衍生內容。

## Speech profiles

Add a separate `[speech]` table to the **same** file selected by `GLM_MODELS_FILE`
(default `~/.config/google-lm/models.toml`). Existing chat `[profiles]` and
`[defaults]` stay unchanged. No profile configured means script-only generation.

```toml
[speech]
default = "taiwan"

[speech.profiles.taiwan]
provider = "edge"
[speech.profiles.taiwan.voices]
en = ["en-US-AriaNeural", "en-US-GuyNeural"]
zh-Hant = ["zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural"]

[speech.profiles.local]
provider = "openai_compat"
base_url = "http://127.0.0.1:YOUR_SPEECH_PORT/v1"
model = "tts-1"
# Optional; name of an environment variable, never an inline credential.
api_key_env = "SPEECH_API_KEY"
# Default voices for openai_compat when omitted: ["alloy", "echo"]
[speech.profiles.local.voices]
en = ["alloy", "echo"]
zh-Hant = ["alloy", "echo"]

[speech.profiles.tones]
provider = "fake"
```

What each provider receives, what it costs to try, and what is verified:
- `fake`: Local, zero-cost provider that generates deterministic 24 kHz mono
  16-bit PCM sine-wave **tones, not intelligible speech**, with default voices
  `["tone-1", "tone-2"]`. Verified end-to-end in automated tests (normalization,
  MP3 assembly and chapter tags, checkpoint resume, and post-publish segment
  cleanup).
- `openai_compat`: Sends `POST {base_url}/audio/speech` with JSON
  `{"model": model, "input": text, "voice": voice, "response_format": "wav"}` and
  optional `Authorization: Bearer $API_KEY_ENV`. Defaults to voices `["alloy", "echo"]`
  when `[speech.profiles.<name>.voices]` is omitted, honors numeric/HTTP-date
  `Retry-After` on 429/503, and retries transport failures with bounded attempts.
  Cost depends on the configured endpoint (zero for a local server; per-character
  provider pricing for a hosted API). Verified against a local HTTP peer in
  automated tests; **no remote `openai_compat` speech service was called during
  automated verification**.
- `edge`: Calls `edge_tts.Communicate(text, voice, receive_timeout=...)` using
  default neural voices `["en-US-AriaNeural", "en-US-GuyNeural"]` (`en`) and
  `["zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural"]` (`zh-Hant`), returning MP3
  chunks decoded by `ffmpeg`. Uses Microsoft's remote Edge speech service over
  the network (no API key, subject to remote service availability and rate
  limits). Verified against an in-process stub in automated tests; **no real
  remote `edge` speech service was called during automated verification** (live
  probing is opt-in via `glm studio speech-check PROFILE` or `pytest -m live`).

Speech profile configuration, two-host voice availability, `base_url` /
`api_key_env`, and `ffmpeg` availability (plus `edge_tts` for `edge`) are
validated **before** spending any LLM calls on the outline or script, for every
speech provider. Sentence boundaries split long turns without splitting decimals,
version numbers, abbreviations, ellipses, or URLs, and preserve Chinese spacing;
pronunciation substitutions affect spoken text while preserving the cited
transcript.

Install optional Edge support with `uv --directory server sync --extra speech-edge`
or `pip install 'google-lm[speech-edge]'`. Nothing imports it unless selected.
The installed edge-tts 7.3.1 distribution was inspected: LGPLv3, with its
`srt_composer.py` under MIT (see that distribution's LICENSE). It contacts
Microsoft's remote speech service and needs network access. Studio does not copy
its code. Speech availability, voice support and use of that service depend on
the provider; external provider calls are covered only by explicitly live tests.

`ffmpeg` is required at preflight and assembly for every speech provider so final
audio is always encoded as `32 kbps` mono 24 kHz spoken-word MP3 (`~0.23 MiB/min`)
with loudness normalization and ID3v2.3 chapter metadata, never silently stored as
uncompressed WAV. Intermediate per-sentence WAV checkpoints (`speech:%`) are
retained while a job is running (or on the latest failed/cancelled attempt so
`resume` reuses completed segments) and are deleted from `studio_steps` and purged
from `blobs` in short lock-free transactions **after** `publish` commits, without
holding the `jobs` row lock. Both `ready` and `failed`/`cancelled` scheduled runs
are bounded by `GLM_STUDIO_SCHEDULED_KEEP` (default 14), and superseded failed or
cancelled scheduled runs have their intermediate `speech:%` WAV segments purged so
a failing schedule never accumulates unbounded audio blobs.

## Controls and configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `GLM_STUDIO_CONTEXT_TOKENS` | 120000 | Total prompt plus output reservation per call |
| `GLM_STUDIO_TOTAL_TOKENS` | 600000 | Durable total reserved token budget per artifact |
| `GLM_STUDIO_OUTPUT_TOKENS` | 8192 | Maximum per-call output, also capped at context/3 |
| `GLM_STUDIO_GENERATION_TIMEOUT` | 600 | Total seconds per generation call / 每次生成呼叫的總時限（秒） |
| `GLM_STUDIO_SPEECH_CONCURRENCY` | 2 | Concurrent speech calls per job, maximum 4 |
| `GLM_STUDIO_SPEECH_RETRIES` | 3 | Maximum speech attempts |
| `GLM_STUDIO_SPEECH_TIMEOUT` | 120 | Total seconds for one speech operation, including retries / 每次語音操作的總時限（含重試，單位為秒） |
| `GLM_STUDIO_SCHEDULED_KEEP` | 14 | Ready and failed/cancelled artifacts retained per recurring schedule |
| `GLM_STUDIO_FFMPEG` | `ffmpeg` | Executable name/path required for speech normalization and MP3 encoding |
| `GLM_PUBLIC_URL` | unset (`None`) | Reachable base URL for notification links and podcast URLs; omitted when unset |
| `GLM_MODELS_FILE` | existing setting | Chat and speech profile TOML file |
| `GLM_SPOOL_DIR` | existing setting | Disk-backed temporary audio work directory |

Notebook `settings.studio` (`context_tokens`/`max_input_tokens`,
`output_tokens`/`max_output_tokens`, `total_tokens`) can lower these caps for a
notebook, but can never raise the operator's or model profile's ceiling.

Use existing worker concurrency settings to bound work across notebooks. Avoid
long instructions with very small context windows. The notebook source manifest
and summaries remain in the same Oracle database; there is no filesystem state.

```sh
glm studio kinds
glm studio estimate my-notebook study_guide --language zh-Hant
glm studio speech-check local --language en
glm studio make my-notebook briefing --language zh-Hant --focus '本週研究重點'
glm studio make my-notebook custom --instruction 'List the unresolved questions'
glm studio make my-notebook audio_overview --speech-profile taiwan
glm studio list my-notebook
glm studio show my-notebook ARTIFACT_ID
glm studio export my-notebook ARTIFACT_ID briefing.md --format markdown
glm studio schedules my-notebook
glm studio schedule-pause my-notebook SCHEDULE_ID
glm studio schedule-resume my-notebook SCHEDULE_ID
glm studio schedule-delete my-notebook SCHEDULE_ID
glm worker
```

`glm studio speech-check PROFILE` probes every configured voice and language on
the profile, verifies `ffmpeg` normalization, and reports per-voice and total
`elapsed_seconds` / `elapsed_ms`. `glm studio export` writes Markdown, HTML, or
CSV (for `flashcards` and `quiz`, including `Choices`, `Correct`, and
`Verification` columns) with clickable `/n/{slug}/passage?source=…` citation links.

The API also exposes private podcast subscriptions and reusable instruction
management; see [the Studio API contract](api/studio.md). The podcast feed token
stays a capability in the URL (`?token=…`) and is stored as plaintext in
the notebook's `studio_feed` table because a podcast client cannot send an `Authorization`
header; both the notebook owner and bearer tokens with `tokens` scope can view
(`GET /feed-token`, non-rotating) or rotate (`POST /feed-token`) it. Anyone
holding the link can listen.

## Verification

```sh
pytest-disktmp uv --directory server run pytest -q tests/test_studio.py
make check
GLM_SHOTS_DIR=/path/to/shots make e2e
uv --directory server run python ../dev/studio-demo.py
```

The demo requires the supplied `GLM_TEST_ADMIN_*`, `GLM_PORT`, a built `web/dist`
and Playwright. It creates a unique `GLMT_` schema, starts the actual API and
worker, ingests bilingual text, generates briefing/mind map/audio, verifies exact
citation slices, and checks the production UI in Chromium. Processes and schema
are removed even on failure. It makes no remote model or speech calls.
Evidence is written under `.agent/studio-demo`; set `GLM_STUDIO_REPORT_DIR` to
choose another output directory.

The opt-in live test requires `GLM_STUDIO_LIVE_MODELS` (including a fake chat
profile named `fake`) and `GLM_STUDIO_LIVE_SPEECH_PROFILE`:

```sh
pytest-disktmp uv --directory server run pytest -q -m live \
  tests/test_studio.py::test_live_one_minute_speech
```

Live tests are excluded from `make check`. Mechanical verification checks exact
or canonically equivalent, whitespace-normalized quote substrings via `glm.answer.quotes`
and NFKC-normalized digit figures and dates against cited passages, narrowing
each verified citation to its quote's Unicode code-point `[char_start, char_end)`
range unless that passage's own full text contains an accepted figure or date that
its own quote does not contain, in which case the citation covers the passage while
every other citation stays on its quote. It does not catch figures written in Chinese numerals (such as `三成五` or
`一千兩百萬`), a magnitude word such as "million" or `萬`/`億` paired against bare
digits, or proper names/paraphrases; it also cannot establish that a model's
interpretation is true. Review the citation snapshots.
已驗證的引用預設縮減至其引文的 Unicode 碼位區間 `[char_start, char_end)`；僅當該段
原始段落全文含有其引文未包含但檢查接受的數字或日期時，該引用才擴展以涵蓋該段落與佐證，
其餘引用仍維持在各自的引文範圍。

## Local measurement and browser permissions

The ordinary Studio tests keep the small functional checks. Run
`./dev/test.sh tests/test_studio_measurements.py -m measure -s` for five- and
thirty-minute local audio assembly measurements before releases or when assembly changes.
It reports elapsed time, encoded bytes and Python allocation peaks; the peak does not
include ffmpeg process memory. Inputs are synthetic PCM, with no model or speech service.
The test uses the disk-backed temporary directory and removes assembly intermediates.

Read-only browser sessions can view and export artifacts. Creating, resuming, deleting
and scheduling require write scope; private podcast management requires tokens scope.
A session that expires uses the shared sign-in prompt and preserves the open form.
Studio status labels use states and codes; raw failure details remain diagnostic text.
