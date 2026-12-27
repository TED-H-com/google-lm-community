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

See [known limits](ROADMAP.md) and [contribution guidelines](../CONTRIBUTING.md). Pull request history starts with this repository.

<!-- pull-requests:start -->

MERGED 0 · OPEN 0 · DRAFT 0 · CLOSED 0

| PR | 狀態 State | 基底 Base | CI | 工作 Work |
|---|---|---|---|---|

<!-- pull-requests:end -->
