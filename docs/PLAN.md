# Community edition

An import keeps the upstream file in place. Each notebook stores its own evidence and history in Oracle AI Database 26ai. Exported snapshots are portable.

```mermaid
flowchart LR
  Files["Local files or cloud folders"] --> Queue["Import and index"]
  Queue --> Oracle[("Oracle notebook")]
  Oracle --> Cite["Answers with versioned citations"]
  Oracle --> Backup["Encrypted .glma archive"]
  Backup --> Folder["Local folder or cloud storage"]
  Backup --> Read["Offline search"]
```

See [known limits](ROADMAP.md) and [contribution guidelines](../CONTRIBUTING.md). For the latest status beyond this snapshot, see [all pull requests](https://github.com/TED-H-com/google-lm-community/pulls?q=is%3Apr).

<!-- pull-requests:start -->

MERGED 2 · OPEN 0 · DRAFT 0 · CLOSED 0

| PR | 狀態 State | 基底 Base | CI | 工作 Work |
|---|---|---|---|---|
| [#1](https://github.com/TED-H-com/google-lm-community/pull/1) | MERGED | main | PASS | Update document processing, math rendering and the Vitest toolchain |
| [#2](https://github.com/TED-H-com/google-lm-community/pull/2) | MERGED | main | PASS | Keep quickstart compatible with pnpm 12 release-age checks |

<!-- pull-requests:end -->
