# Files in chat and connection recovery

Source qualification on 15 December 2026 covered
[OpenAgent](https://github.com/openagent-uno/openagent/commit/32bc62f5878c608ee015b1c9b17cf27556e087ea)
with [Core](https://github.com/openagent-uno/openagent-core/commit/05cd15b10d4bda899e6f8a854a19e3cfe90d5de9)
`1.2.0b4+rich.7`. Results apply to this source combination. No public
installer or release tag was qualified by these checks.

## Authenticated chat

The App renderer ran in a headless browser with a test desktop preload,
an authenticated device connection over Iroh, a deployed server and a live
model. Two new private conversations used synthetic data. Automatic recall
introduced three protected sources in each.

| Check | Observed result |
| --- | --- |
| Connect and verify the selected identity | 6 of 6 new connections succeeded. |
| Ask for a new text attachment | One tool call prepared the TXT. The rendered reply offered the correct 17 bytes before and after reopening. |
| Ask for a new archive | Both downloads of the 130-byte ZIP contained the expected single entry and content. |
| Reopen earlier conversations | An original upload and a previously generated text file retained the expected SHA-256 digests. |
| Alternate transcript reads and verified downloads with two readers | 20 of 20 checks passed. |

## Automated coverage

The paired source suite passed 75 tests and 10 subtests. It covered tool
instructions, original and generated attachments, staging, source revocation,
HTTP and WebSocket delivery, stalled lookups and partial writes. The failure
cases used controlled transports. The live checks above exercised normal
connections and downloads.

Separate overlapping runs passed 90 compatibility checks and 42 tests
with 3 subtests on isolated PostgreSQL. That run skipped one SQLite-only
case. The protected document sink requires SQLite. External storage
integrations, native installation and messaging provider acceptance remain
outside this qualification.

See [publication prerequisites](../attachment-preview.md#private-document-exports)
and [recovery limits](../site/guide/gateway.md#connection-recovery).
