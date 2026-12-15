# openagent-dashboards

Product-owned dashboards implementation. Consumes the independently versioned Core package; Core must never import this package.

## Action snapshots and recovery

Executable view snapshots include `actionReceipts` keyed by action ID. Each
entry has the latest run ID, status and timestamps for this actor and view
revision. Inputs and results stay out of these receipts.

For both the REST action endpoint and the `ui_action` WebSocket frame, send
`observed` with the last `receiptId` (null before the first run) and a
`versions` object containing every displayed data key and its integer version.
The runtime checkpoints pending events for that view and holds its data lock
until SQLite claims the idempotency key. The action executes after both locks
are released. A conflict requires a refresh and user review. Retransmitting
the original idempotency key always looks up the existing run after the usual
authorization and revision checks.

An interrupted run can have external effects. A cancelled or timed-out run,
or a running record older than ten minutes, appears as `uncertain`. Check the
destination before retrying. A fresh attempt requires a new key and an explicit
`observed.retryUncertain: true` with the matching receipt ID and data versions.
A late completion invalidates that confirmation. Older clients can replay
their original key and see the stored status. They cannot start another
attempt while the latest outcome is uncertain.
