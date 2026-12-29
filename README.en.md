# google-lm · Self-hosted research notebooks

[Project page and interactive demo](https://ted-h-com.github.io/google-lm-community/en/) · [繁體中文](README.md) · [Install](docs/INSTALL.md) · [Import files](docs/IMPORT_SOURCES.md) · [Storage](docs/STORAGE.md) · [API](docs/API.md)

Collect documents, web pages, recordings and notes. Ask questions in English or Chinese and open each citation at the exact passage in the source version used for the answer. This is an independent project unaffiliated with Google or NotebookLM.

**The live workspace requires Oracle AI Database 26ai.** Run [Oracle AI Database Free](https://www.oracle.com/database/free/get-started/) locally with Docker or use Oracle Cloud’s [Always Free Autonomous AI Database](https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/autonomous-always-free.html), subject to eligibility, region and capacity. Google Drive and other folders can hold source documents and encrypted notebook backups.

![Lake walks demo with three sources, a cited answer and the original passage highlighting the 3.2 km Willow Loop.](docs/images/workspace-en.png)

## Ask your first question

Use Linux x86-64, Git, [uv](https://docs.astral.sh/uv/), Node.js 24+, pnpm, libseccomp2 and access to a local Docker Engine socket. The first run needs network access and several GB of disk space for dependencies, the database image and the multilingual E5 model.

```sh
git clone https://github.com/TED-H-com/google-lm-community.git
cd google-lm-community
./quickstart
```

1. Wait for `Open / 開啟`, then visit the [local URL](http://127.0.0.1:18880). Sign in with the contents of `~/.config/google-lm-community/owner-token`. Keep the token private.
2. Open **Lake walks** and ask “How long is the Willow Loop?” Follow the citation number to verify **3.2 km** in the [sample](examples/quickstart/willow-loop.md). The citation parser leaves invalid markers as text with a warning.
3. Press Ctrl+C to stop the app and database. Run `./quickstart` again to resume from the Docker volume.

The demo uses local retrieval and passage matching without an API key. [Choose a model](deploy/quickstart/README.md) for generated answers and [Studio](docs/STUDIO.md) mind maps, flashcards, quizzes and audio overviews. Options include a signed-in Claude Code or Codex CLI, a local model or an API. Remote providers receive prompts and selected passages. Quotas and costs depend on your account. Audio rendering also requires speech configuration.

## Where your data lives

| Goal | How it works |
|---|---|
| Read files from Google Drive, OneDrive, Dropbox, WebDAV, S3 or local folders | [Preview and import with rclone](docs/IMPORT_SOURCES.md). Run again for new versions. Deleting a remote file leaves the notebook copy intact. |
| Keep a whole notebook on a NAS or in the cloud | [Save an encrypted .glma backup](docs/STORAGE.md). The helper omits application credentials and reads the copy back before reporting success. |
| Look up evidence without Oracle | [Search a snapshot offline](docs/READ_ARCHIVE.md) by literal text, with source versions and character offsets. |
| Edit, run vector search, chat, schedule jobs or restore | Each notebook uses its own Oracle 26ai database or dedicated schema for the files, versions, vectors, conversations and citations. |

In a second terminal, configure a Google Drive remote named `gdrive` with `rclone config`. This command previews files in `Research`. Follow the [import guide](docs/IMPORT_SOURCES.md) to check provenance and authorize writes.

```sh
./quickstart python tools/import_sources.py welcome gdrive:Research --provenance original
```

## Further reading

After an MCP client reads the sample notebook, run `./quickstart glm audit reads welcome` in another terminal to check when it read each source. See [read audit](docs/api/mcp.md#read-audit) and [1.2.0 upgrade notes](CHANGELOG.md).

- [Operations](docs/INSTALL.md) · [Cloud](docs/CLOUD.md) · [Archive format and recovery](docs/BACKUP.md) · [Architecture](docs/ARCHITECTURE.md)
- [MCP and Joplin](docs/CONNECT.md) · [Telegram and Discord](docs/CHANNELS.md) · [Publisher API](docs/api/publish.md). `ted-brain` is an optional external publisher. Startup and import work independently.
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
