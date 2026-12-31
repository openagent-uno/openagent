# Shared sessions (additive API)

OpenAgent owns execution; authenticated clients attach to it. This API adds
shared text turns, steering, serialized commands, replay and presence without
requiring a particular host, organization model, identity provider or connector
catalog. It is an optional gateway API, not a replacement for the existing
audio/video or client-machine capability protocol.

OpenAgent App 0.18 and CLI 0.17 discover it with `GET /api/collaboration`
(`version: 1`) and use it for ordinary text and session commands by default.
Only 404/405 selects the older native transport; authorization and temporary
server errors must not silently select a different writer.

## Historical document access

A session that reads a SQL vault note records the exact revision in the runtime.
The gateway checks those sources for the authenticated viewer when returning
historical messages, runs, journal events, task displays and session summaries.
A legacy projection covering several turns withholds the session if one source
is unavailable. The runtime can still admit and expose an independent turn.
The search index omits document-dependent sessions. Attachment metadata,
filenames and bytes also require every protected source session. Generated
attachments retain their origin receipts even when they have no chat link.

The chat and collaboration WebSockets recheck queued frames and reconnect
snapshots before sending them. A host collaboration policy controls membership
and the gateway also checks document revisions for every allowed session.
Saved MCP App displays repeat the source check on polling and on subsequent
interactions with an open handle.

## Observe

Open `GET /ws/collaboration` through the same certificate-authenticated transport
as `/ws`. After `{"type":"auth_ok","shared":true}`, send:

```json
{"type":"observe","sessions":["chat:1"],"focus":{"kind":"session","id":"chat:1"}}
```

`sessions` selects up to 16 transcripts. `focus` is optional and can refer to a
`session`, `workflow`, `scheduled_task` or `event`. To observe execution inside
an automation, include its actual child session ID. A separate socket is an
independent presence lease, including two tabs using the same account.

- `shared_state`: `session_id`, monotonic `revision`, and up to eight `turns`.
  Replace the prior snapshot; never append its text as a delta. Turn `runId`
  identifies the submitted `request_id`, not the provider's persisted run ID.
  Optional `providerRunId` links the replay to the canonical session run.
  Messages contain the authenticated author's handle/display and current text.
- `shared_presence`: authorized people with `userId`, `name`, and `target`.
  Same-person/same-target leases are deduplicated. Applications can resolve
  avatars from their own directory using these stable identities.
- `shared_revoked`: discard that session's live cache immediately.
- `resource_event`: refetch the affected resource through its normal API.
- `auth_error` (close code 4001, or 4003 before the greeting): the gateway
  refused this device. Discard every observed transcript and local draft of it.
- Any other close: discard live text/presence and reconnect before showing
  another snapshot. Keep the transcript and unconfirmed messages: nobody
  withdrew access. The gateway closes with 1013 when it could not check access
  or read storage, and answers the upgrade with 503 instead of 403. Back off
  until a snapshot, presence or `pong` arrives; a greeting alone does not prove
  that the storage behind it works.

Opening/closing this socket never starts/stops work.

Updates coalesce for 40 ms. Producers perform no observer network/authorization
I/O. Replay is bounded to 128 sessions, eight turns/session and 131072 characters
per input/response; `truncated` indicates the cap. Completed tails expire after
60 seconds; durable history remains in the regular session APIs. A reconnect
always receives a fresh authorized snapshot, with no cursor to recover.

## Send, steer, command, stop

Create/claim the durable session through the normal session API first. The
native policy requires ownership or an explicit `admin` ACL grant to write;
public/installation sharing or a `view` grant permits observation only.

```http
POST /api/collaboration/turns
Content-Type: application/json

{"session_id":"chat:1","request_id":"request-uuid","message":"Adjust the answer","delivery":"steer"}
```

`delivery` is `queue` (default) or `steer`. Every message has a distinct author;
messages from different people are never coalesced. Steering cooperatively
interrupts generation, preserves available partial text and serializes the new
turn. The runtime alone cancels the exact steering target. Releasing a stream
reader does not stop the provider by session ID. If the old run outlives that
reader, a bounded observer sends another `session` / `updated` notification
after it finishes. Authorized clients can refresh history without replaying
either input. The gateway tracks up to 128 such readers for up to one hour
each and releases them on shutdown. A detached provider can still block direct
commands with 409. Missing terminal frames cannot leave the collector holding
the session lock.

Commands are messages (`/compact`, `/model runtime:id`, `/model auto`, `/context`,
`/status`, `/queue`, `/help`, `/usage`, `/stop`). They execute under the same turn lock;
model selection validates native ACLs, enabled models and providers. Command
results are broadcast and recorded as `command/result` in the session journal.
`GET /api/collaboration/{session_id}/commands` returns the most recent 64
command results with stable turn IDs, after checking the current session ACL.
Host administration commands are not part of this session API.

Automatic session names come from the first meaningful user request. Technical
slash commands are never used as names, and a legacy `New Chat`, session-id or
slash-command title is repaired by the next real request. REST chat persists and
broadcasts that title together with the authenticated owner before dispatch.

```http
POST /api/collaboration/stop
Content-Type: application/json

{"session_id":"chat:1","request_id":"request-uuid"}
```

Stop targets exactly one active/queued request. Cancelling a queued request
cannot stop another author's active turn. An executing command completes its
atomic operation rather than being cancelled halfway through compaction.

The HTTP result contains `request_id`, `session_id`, `response`, and optional
`model`, `errored`, `interrupted`. Losing/aborting that HTTP connection does not
cancel execution. Retrying the same ID/payload/author returns the same task or
result; changing the payload/author conflicts with 409. Authorization is checked
again before admission, after queue waits, and before returning cached content.
A refusal is 403. When access cannot be checked, the turn, stop and command
routes answer 503: nothing was refused, and a turn can be retried with its ID.
The process-local task cache retains up to 256 requests for 60 seconds after
completion. At capacity the gateway returns 429.

When discovery advertises `durable_turn_replay: true`, ordinary chat turns
also use the runtime's persisted admission record. After the cache expires,
a matching request observes the existing run under current permissions. A
different author, session, input, model or attachment list cannot reuse it.
Keep the original request ID. Check `GET /api/runtime/runs/{request_id}` first.
A missing receipt (404) alone does not prove that the original request failed.
With this capability the client can offer a manual retry queued behind any
current work. Never automatically repeat a POST on reconnect. This contract
excludes slash commands, which only have the process-local cache, and assumes
the original runtime records are retained.

An idle legacy session can switch to this transport. A running legacy turn must
finish first (409). While the shared runtime owns the session, legacy stream,
chat, model-pin and delete mutations are rejected rather than running a second
writer. An idle shared runtime can hand back to a native stream immediately;
observation does not hold it open. Audio/video remain on the native transport.
Wait for an active native turn to finish before changing transport.

An optional `attachments` array accepts up to 32 public uploaded artifact refs.
The native artifact ACL is checked for the authenticated author; local paths
cannot be submitted remotely. `client_instance_id` selects an exact capability
host already registered by that verified device. It cannot select another
device, and is never persisted as a preference for future automated turns.

A refused attachment answers before the turn is dispatched: 404 when the
reference is unknown or not readable by this author, 413 when it exceeds the
inbound limit, 503 when stored bytes fail their integrity check, and 400 for
any other rejected reference. None of these confirm that a given artifact id
exists — an opaque id is not a bearer token.

## Native sharing management

`GET /api/collaboration/{session_id}/members` returns owner, can_manage and
current grants. Only the native owner may PUT `{handle, permission}` with
permission `view`, `admin` (collaborate), or null (remove). A revoke wakes
observers and interrupts a writer that no longer has access. These management
routes are disabled when an embedding host supplies its own authorizer.

Member updates advance the resource and every currently valid grant in one
transaction. Adding, changing or removing one member preserves other members'
access and active turns; obsolete ACL generations are never revived or listed.
When a member loses write access, the gateway rechecks the affected writer
and uses the authenticated owner's authority to stop that exact run. The
runtime checks the cancellation against the current session policy.

## Host policy boundary

By default the gateway uses its canonical session/resource ACLs and certificate
identity. Device revocation wakes observers and cancels only the revoked
device's active shared turn. Every delivered snapshot is authorized again.
A device roster that cannot be read closes the device's transports too, but it
is recorded as unverified rather than denied and is never sent as `auth_error`.

An embedding host may assign an async in-process callable to
`gateway.collaboration_authorizer(request, targets, permission)`. It returns
`{userId, name, allowed}`; `permission` is `view` or `admin`. The result may only
narrow the requested target set. Raise `PermissionError` to refuse the device;
any other exception means that the policy could not answer. Device authentication/revocation checks still
run before and after the callback. This is not a remotely configurable endpoint
and cannot replace the authenticated tool principal with client-provided text.
Native management operations retain their native authorization checks.

Use `collaboration.service(gateway).hub.resource(kind, action, id)` to invalidate
views after a host-side policy/resource change. OpenAgent's resource broadcasts
already do this. No workspace/project logic, external connector catalog,
host-specific tokens or user-directory synchronization is embedded here.

## Verification

`python -m unittest scripts.tests.test_collaboration -v` exercises two-account
aiohttp sockets, SQLite ACLs, real StreamSession/BatchedChannel execution with a
deterministic model, replay, concurrent steering/commands, revocation, exact
queued stop, missing terminal frames, late completion after failed steering,
provider detachment and transport guards.
The model double does not write provider runs; canonical message-part projection
is stubbed in those tests. Native stream, command, cross-device, capability and
session-pin regression suites run separately. No paid provider is needed.
