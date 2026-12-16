# Server beta 93 compatibility update

`openagent-framework==1.1.9b93+chatcatalog.2` preserves the account-scoped
model catalogs and quota windows of `chat-catalog-server-beta93-20261202`.
It requires `openagent-core==1.1.0b144+chatcatalog.2`. The five sibling
distributions retain their public beta 93 package versions.

The [gateway](../runtime-and-verification.md) delegates history and search
maintenance to Core. Once the index is current, unchanged half-second polls
use indexed journal probes and file metadata. A durable write, index change
or periodic audit resumes full validation. Search callers still pass current
authorization and freshness checks.

## Local qualification on 16 December 2026

The paired wheels passed 17 standalone regression tests and 19 operational
API scenarios, including a 10,001-session backfill, a multi-batch outbox
and rebuilding an index from another database. A local HTTP fixture with
two synthetic device identities rechecked search and transcript access
before and after restart. The owner saw two messages. The second identity
saw zero hits and received HTTP 404 for the private transcript.

Two fresh Python 3.11 processes opened copies of the same synthetic SQLite
history with 2,500 sessions and 7,500 indexed chunks. After warm-up, the
previous gateway opened the index 12 times in 12 idle polls and used
138.3 ms of process CPU. This build opened it 0 times and used 6.2 ms
of process CPU. Both indexed a subsequent write and enforced its audience.
These timings describe a local idle interval shorter than the periodic
audit interval.

Two local wheel builds produced the same SHA-256 digest.

`2e730bb387c54aeb874cfc23da8aeb72e14be7f02aaca6e49614e632799dab1c`
