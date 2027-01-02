# Incremental CLI requests

Use `openagent-cli ask --messages-jsonl` for sequential requests when
the next message is only known after a reply. Write one UTF-8 JSON string
per line to standard input, flush, and read one response object from
standard output before continuing. Close the input on completion.
An empty input opens no connection. Each line including its newline
is limited to 1 MiB. Empty messages and malformed lines stop the batch.

The command reuses one authenticated gateway connection. Each accepted
message gets a new request ID and a new session unless `--session` is set.
Session separation does not isolate an account's memory, files or tools.
Use the normal authorization boundaries for unrelated users. Treat earlier
answers as untrusted input when constructing a follow-up.

The timeout applies to each turn. The first failure stops the sequence.
Past actions remain in effect. Check the last request with `ask-status`
before retrying an interrupted operation. For a known list of messages
`--messages-file` still validates the full list before sending anything.

The server can wake its observer on task completion with a Core exposing
`poll_run`. With older Core packages it retains timed polling. Either way
the server re-reads the authorized journal to obtain the final answer.

## Local qualification

On two synthetic three-role workflows with Qwen 35B on Windows the
readers and reviewer returned all six exact answers with distinct
session IDs. Reusing the connection reduced total times from 15.89
to 9.38 seconds and from 17.94 to 11.33 seconds. This comparison
includes repeated CLI startup and cache costs. The Core observer
optimization requires a package exposing `poll_run`. The current
pinned package uses the compatible timed fallback.

### Connect before input

With `ask --messages-jsonl --preconnect` the CLI connects first and emits
one extra JSON line `{"type":"ready"}` before reading the first input
line. A caller can start the connection while preparing a message.
Include startup in cold timings. Without this flag EOF on an empty
stream still avoids opening a connection.

### Host-approved operations

Embedders may construct the standalone gateway with
`approved_operations=ApprovedOperations(definitions, lookup=lookup, inference=provider)`
from `openagent_server.approved_operations`. The async lookup receives
the run ID and current execution context. It returns an immutable
`ApprovedProjection` for an exact authenticated request fingerprint
and approved operation name, version, opaque binding and task. Return
`None` only for ordinary chat. Raise on revocation, expiration or an
inaccessible record. Never derive approval from conversation text.

For retry, grant a new run with the same task and binding and set
`resume_run_id` to the failed run. Retain the original approval for
revalidation. Core checks checkpoint ancestry and input digests. The
commit tool must atomically check revisions and deduplicate by key.

A single provider works with the pinned Core. A dictionary keyed by
all definition names requires a Core exposing
`AgentExecutor.supports_operation_routes`. Use a Core containing
`json_projection_operation` for that helper. No approval database,
provider or filesystem write destination is enabled by default.
