# Read an archive without Oracle / 不用 Oracle 讀取封存

This **read-only snapshot reader** searches existing `.glma` notebook archives on
your computer. It requires Python dependencies from this repository, but no Oracle
server, model login, API key or application configuration. It does not create a
live notebook, import new sources, generate answers, synchronize Drive, or provide
a replacement database backend.

這個**唯讀快照工具**直接搜尋電腦上的 `.glma` 筆記本封存。需安裝本專案的 Python
依賴，但不需要 Oracle 服務、模型登入、API 金鑰或應用程式設定。它不是非 Oracle
的完整工作區：不能新增來源、產生回答或同步 Drive。

From the repository root / 在專案根目錄執行：

```sh
uv --directory server sync --locked
uv --directory server run python ../tools/read_notebook.py /path/to/notebook.glma '臺灣'
uv --directory server run python ../tools/read_notebook.py /path/to/notebook.glma 'shade' --limit 10
```

For an encrypted archive, supply a private file containing its passphrase on the
first line. Do not put the passphrase in command arguments. A terminal prompts
without echo when no file is supplied; unattended runs fail if the secret is
missing. The existing `GLM_ARCHIVE_PASSPHRASE_FILE` or `GLM_ARCHIVE_PASSPHRASE`
environment settings are also supported. The reader uses the application's
existing archive verification and encryption implementation.

加密封存以私人檔案首行提供密碼，勿直接寫入命令參數。互動式終端可隱藏輸入密碼；
非互動模式缺少密碼就停止，也支援現有封存密碼環境變數。

```sh
uv --directory server run python ../tools/read_notebook.py /path/to/notebook.glma '臺灣' \
  --passphrase-file /private/archive-passphrase
```

The JSON output contains exact source IDs, versions and `char_start`/`char_end`
ranges (zero-based, end-exclusive **Unicode code points**), the matched `quote`,
and a bounded snippet with its own range. Matching is literal substring search,
case-insensitive by default; `--case-sensitive` preserves case. Chinese and English
can both be searched, but this is not semantic retrieval or translation. Matching
does not normalize Unicode spellings, and occurrences do not overlap.

JSON 會列出來源 ID、版本、精確引用及片段範圍。位置從 0 起算，以 **Unicode 碼位**
計數，結束位置不包含在內；不是 UTF-8 位元組或 JavaScript UTF-16 索引。搜尋是
字面子字串，預設不分大小寫；不是語意檢索，也不會翻譯或改寫文字。

- Default: current versions of enabled, ready, undeleted **original** sources.
- `--all-versions`: include archived older versions of those eligible sources.
- `--include-derived`: also show derived sources, labelled `provenance="derived"`
  and `independent_evidence=false`. They never become independent evidence.
- `--limit` bounds returned matches (1–200; default 20), while `total_matches`
  reports all matches in the selected scope. `--context` controls snippet context
  (0–500 code points per side; default 80).

預設只搜尋啟用、已就緒、未刪除的原始來源之目前版本。歷史版本與衍生來源需明確
開啟；衍生資料始終標註為非獨立證據。所有狀態都是封存當下的快照，不代表目前的
線上權限或內容。持有可解密封存的人可讀取其資料；請妥善保管檔案與搜尋輸出。

The complete archive is verified before searching, source metadata is collected in
a second validated pass, and the search pass also finishes verification **before
any result reaches stdout**. Replacing the pathname cannot swap the open file;
changes to the open file fail verification or its final file-stat check. Corruption,
wrong passwords, unsupported source metadata and exceeded limits fail closed.
Checksums establish internal consistency, not the identity or trustworthiness of
the archive's creator.

Default resource limits: 512 MiB archive file, 1 GiB inflated stream per pass,
16 MiB text per searched source version, 50,000 source records, 16 MiB retained
source ID/title bytes, 2,000,000 records and 16 MiB per record. Results and metadata
are bounded; document text is held one source version at a time. Python object
and decoding overhead are additional. Encrypted archives default to a 64 MiB
key-derivation memory budget. The `--max-*-mib` options allow explicit increases
within their advertised bounds; they are not automatic. Oversized documents cause
failure, not silently incomplete results. Runtime is proportional to the archive
size, with three sequential reads; there is no persistent search index.

工具先完整驗證封存，收集來源資訊及搜尋時再次驗證，完成前不輸出結果。預設限制
封存與展開大小、來源數、單篇文字與輸出筆數；超出就明確失敗，不會靜默略過。
搜尋會依序讀取封存三次，不建立索引或任何持久狀態，也不連線到外部服務。

This reader prints no settings, access tokens, raw BLOBs or archive manifest.
Its search results can still contain private source text: redirect output only to
a location you control. `uv sync` / an initial `uv run` may download software;
after dependencies are installed, use `uv --offline --directory server run
--no-sync python ../tools/read_notebook.py ...` for offline execution.

```sh
pytest-disktmp uv --directory server run pytest -q ../tools/tests/test_read_notebook.py
```

Tests use synthetic plain/encrypted archives and do not require a database.
