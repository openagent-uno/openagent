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
