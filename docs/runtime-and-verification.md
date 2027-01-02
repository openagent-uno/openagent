# Standalone runtime integration and qualification

## Source checkout

The identity directory reads users and memberships in a single SQLite snapshot
per refresh. No cache invalidation is required when access changes.

### Automatic skill qualification

On a dedicated agent with skills and review enabled in `propose` mode, call
`openagent_server.automatic_skill.bind_automatic_skill(agent, skill,
admit_session=..., matches=...)` after startup and before accepting traffic.
Use a Core `AutomaticSkill` with a dedicated scope and service actor. Grant
activation only for that scope. Supply a trusted local catalog, a selector
returning catalog keys and deterministic regression checks. The host must
authenticate both the parent session at receipt and the current request
when matching. Never derive grants or replay checks from a model reply.

An approved catalog entry is selected automatically only when every check
passes and at least one improves. Record actual uses and outcomes through
`ReviewWorkflow.record_use` and `outcome` so corrections, reopened requests
and failures retire that version. Disabling review or detaching the binding
stops prompt selection and pending deliveries. Call the returned detach
function on shutdown. No binding is installed by default.

## Runtime dependencies

The server and CLI pin [Core 1.2.0 beta 25](https://github.com/openagent-uno/openagent-core/releases/tag/v1.2.0-beta.25)
and its modules. Recurring schedules become visible to an existing worker only
after missed slots have been advanced. Pending retries remain queued.
The product configuration package uses the matching full
module set. The agent owns the dynamic MCP catalog across members.

When one turn replaces another, Core stops tools delegated by the outgoing
turn before releasing its session. This includes tools admitted while the
stop is in progress. Independent jobs continue. A reader disconnect alone
leaves the turn running. Reopen the session to check the outcome before
retrying any external action.

Use the public, checksum-pinned Channel Bridges 0.1.0b36 wheel. Its contents
match the previously checked-in archive. The server, CLI and browser session
runner use Device Tools 1.0.0b26. The server and CLI select Host Tools
1.0.0b22. Run `uv lock --check` in both application directories and the tests
in `tests/test_python_product_qualification.py` from the repository root.
The tests compare release URLs and checksums across these entry points.
Follow the [product qualification procedure](build-and-release.md#python-product-cohorts)
before publishing the installer.

Local qualification on 22 December 2026 used the eight candidate wheels on
Python 3.11 with published wheels from Core commit `de5e55b4`. The 724 product
checks included two owned desktop host processes. The 49 build checks and
30 collaboration checks passed. The server registry also passed 21 custom
view, 27 operational API, 8 artifact and 8 cross-device session checks.
These tests use local fixtures. Separate release checks cover public
artifacts, native bundles and installation.

## Earlier Core 1.2.0 beta 8 qualification

Local qualification on 16 December 2026 used a clean Python 3.12 environment,
the eight product wheels, the matching Core packages and the checked-in
channel bridge. The product and build suites passed 771 tests and 201
subtests. The single opt-in process test passed separately with
`OPENAGENT_TEST_DEVICE_PROCESSES=1` and the matching desktop SDK on macOS.
The server registry passed 21 custom view, 27 operational API and 8 artifact
checks. A separate read-only HTTP MCP check installed a public documentation
source, queried it as a second member and verified removal after restart.
These checks do not update the public installer or the desktop feed.

## Agent-owned connections

The agent registry isolation check is `tests/test_agent_mcp_isolation.py`.
It starts two local runtimes with the standalone catalog service, the MCP
module and independent stdio servers. Two authorized members install and use
the same source name across sessions. The test restarts both runtimes and
removes one source while checking the other remains available. The test
supplies a deterministic executor and member policy. It exercises no external
login or model provider.

When a model is added without metadata, the server supplies an empty object
to Core. A provider with no catalog results can still register a model. Core
chooses default inputs for language models. Non-object metadata remains invalid.
The registration tests in `tests/test_model_capability_api.py` cover language,
image, speech synthesis and transcription models.

## Runtime integration

The server owns native identity, directory resolution, capabilities, catalogs,
and provider configuration. It supplies a Runtime, SqliteRuntimeStore and
AgentExecutor over the existing operational database. Gateway chat/stream
adapters call the same Runtime; the transport may detach without deleting an
accepted run. A stable request ID reconciles a lost response. Explicit stop
addresses that exact run.

App collaboration reads the durable run receipt after a lost HTTP response.
A queued or running receipt confirms delivery and keeps the live observer
attached. When a receipt is unavailable, the composer reports that delivery
is unconfirmed. The run remains subject to normal cancellation and current
session permissions.

The gateway replays live run events in bounded pages. Idle observers back off
to 250 ms and poll sooner when new events arrive. Runtime admission pressure
returns HTTP 429 with a retry hint. The authenticated Iroh fixture measures
admission, the first client delta and final recovery with a controlled provider.
Hypervisor CPU steal requires a separate measurement on the host.
[Standalone turn recovery qualification](qualification/standalone-turn-recovery-2026-11-24.json)

The server delegates operational history and search maintenance to Core. The
listener and chat admission can become available before the derived search
index is complete. `GET /api/capabilities` reports canonical history and search
readiness separately. While search is warming, `POST /api/search` returns a
retryable HTTP 503. A device can continue reading its canonical chats and
tracking accepted turns during that interval.
[Standalone search warming qualification](qualification/standalone-search-warming-2026-11-24.json)

Native principals derive from verified certificates. The identity adapter
retains both canonical PrincipalRef keys and the existing typed ACL aliases.
Unresolvable historical authors remain unresolved. Current network membership,
device epochs and session ACL recipients are checked again before publication.
History search intersects every recipient's ACL before pagination. Vault and
vault quality diagnostics are private to the registered agent owner unless
`runtime_tool_audiences.vault: installation` explicitly shares that agent's
corpus with current network members; this setting does not merge agent vaults.
For an owner speaking through the Telegram bridge, the bridge certificate has
its own principal. To grant only a specific private Telegram session access to
that agent's vault, configure both `channels.telegram.allowed_users` and
`runtime_tool_audiences.vault_owner_channels.telegram` with the same numeric
sender ID. This does not grant vault access to WhatsApp or other Telegram users.
The interactive bridge grant applies to live private turns only; shared turns
remain outside it, and deferred turns only receive the automation trust below.

The same owner turn may approve automation definitions. Their durable grant is
owned by the Telegram bridge principal, which is not a network user, so the
directory treats it as active exactly while a Telegram channel is configured
and at least one sender appears in both lists above, for this installation's
own network. Removing the owner from either list, or removing the channel,
deactivates every grant that principal captured, as revoking a user would.
While the grant is active its scheduled runs keep the owner's vault: a
deferred, delegated run of this agent with no live ingress, acting for the
bridge principal alone, may discover and use the vault source and read or
publish vault notes. This automation trust covers the vault only; catalog and
automation management and device grants stay limited to live owner turns.
`openagent_server.bridge_vault_access` holds this single policy for both the
live turn and the deferred grant.

An approved automation reaches the durable capability sources captured by the
reviewing account at approval time (`capability:<source>` scopes).
Sources leased to a live client, such as desktop or mobile device tools, are
excluded from the grant. A source configured later becomes available to
scheduled runs when the reviewing account includes it in a subsequent approval.
The constraints on bridge turns apply separately from verified device sign-in.
`GET /api/automations/{kind}/{id}/authorization` lists currently grantable
sources outside an active grant in `capabilities.missing`, alongside
`granted` and `grantable`. When that list is nonempty, the App's
"Approve again" action captures all currently grantable durable sources.

App dashboard capabilities require the authenticated WebSocket registration
and the exact `app_connection_id` on a collaboration turn. Device tools also
require the exact capability instance and consent. The persistent dashboard
service does not advertise a global tool. CLI/channel turns and deferred
work do not inherit an unrelated App registration.

The standalone applies the same source discovery policy to availability
metadata and rechecks the current canonical audience before revealing it.
A configured local MCP recovering from its initial handshake timeout can
appear as temporarily unavailable with zero tools for an authorized turn.

Session authorization reads the current session row, its grants and the
projection registries from the operational database on every check. The
authorizer keeps one read-only connection for these reads and no longer opens
one per check (except on Windows, below). Nothing is remembered between
checks: no row, decision or device state. Each statement is executed, read to its last row and closed in
one step on a single reading thread, and a statement that leaves a
transaction open fails and closes the connection. So nothing stays open
between statements and the next one sees everything committed before it
started. A failed statement closes the connection, and an unreadable database
fails the check. The device and delegation checks at the start and end of
each authorization are unchanged; the coordinator's device lookup is the same
live read, executed and fetched in one step.

The connection keeps no page of the database either. After every statement
it gives up the pages that statement read (`PRAGMA shrink_memory`), so the
next statement reads each page it needs from the files, as a connection
opened for it would. Whatever was written to the database file or the log
in between is read, whether SQLite wrote it or something else did, and
whether or not a size or a time moved: an earlier copy written over either
file in place, also one of the same length, or a second write through a
memory mapping.

What a connection does keep is the files it has opened and the schema it has
read from them. A connection opened for the check would open whatever the
names lead to now and read the schema again. So the files are looked at
before every statement, and the connection is opened again when:

- the database path leads to another file: one renamed into place, or removed
  and created again;
- the database file has another size, time of writing or time of change than
  when the connection was opened;
- the write-ahead log is another file or is gone;
- the last frame seen in the log reads differently: the log was started
  over, or written over in place, as with an earlier copy of itself, shorter
  or of the same length, or with another log;
- the log's index is another file or is gone.

The index is looked at by name only. Opening it and closing it again would
drop the locks SQLite holds on it for every connection of the process.

File times move in steps, so a second write within the same step can leave
them unchanged. A connection opened on times that this process has seen for
less than two seconds is therefore used for the check it was opened for and
no other, as a connection of that check's own was. The two seconds run on a
clock of the process, from when it first saw those times, so a file system
whose clock is behind or ahead of the host's changes nothing. This is the
case for two seconds after the first check and after every change of the
database file. In write-ahead mode the database file changes at a
checkpoint; in rollback-journal mode it changes at every commit, and a
database written at least every two seconds is opened for every check, as
before.

Windows has no time that moves with every write: its `st_ctime` is the time
of creation, and a writer can put the time of writing back. There the
connection is opened for every check, as before, on the one reading thread.

SQLite shares the log's index among the connections to a database. While
another connection stays open, a connection opened for the check reads
through the same index as the kept one, also after the log was written over
in place, or after the index was removed and another process wrote through
a new one: neither reads that write. The database owner's connection is
open for as long as the policy connection is. With no other connection
open, a connection opened for the check would build the index again from
the log, and so does the kept connection when it is opened again.

Not noticed:

- A database file written over in place with another database that has a
  different schema under the same schema number, by a write that moves
  neither the size nor a time: a second write through a memory mapping that
  another process already holds, a write on a file system without a time of
  change whose writer puts the time of writing back, or a write after the
  file system's clock was set back onto the same instant. The rows are then
  read with the schema read earlier. An earlier copy of the same database is
  not such a file: where its schema differs, so does its schema number, and
  SQLite reads the schema again.
- With no other connection open, which the server never has: whatever is
  written over the log or its index in place without the look seeing it.
  The kept connection goes on reading through the index it holds, where a
  connection opened for the check would build the index again from the log,
  and the two can answer differently. The look sees a log whose last frame
  seen reads differently. It does not see:
  - a log written over with a copy taken after the last check, when a
    commit followed that copy and no check followed the commit. The index
    counts frames that the log no longer has;
  - a log emptied by a truncating checkpoint and then written over with an
    earlier log. No frame had been seen in the empty log, so there is
    nothing to compare, and the index counts none of the frames now in it:
    the kept connection reads the database file alone;
  - the index written over in place with an earlier copy of itself. It
    counts fewer frames than the log has, and the kept connection reads the
    earlier state, a grant removed since included.

  While another connection is open, a connection opened for the check reads
  through that same index and answers as the kept one does in all three.
- A file system that answers from a cache, as a network file system may. A
  connection opened for the check has the file system ask its server again
  when it opens the files. The kept connection opens nothing: its look at
  the files' status and its reads of their pages can both be answered from
  the cache for as long as the file system keeps attributes (its attribute
  cache time), so a change made from another host can go unseen for that
  long. Write-ahead mode needs a local file system in any case.

The connection holds the database file open until the authorizer has been
idle for five seconds or is closed, also where it is opened for every check.
On Windows the file cannot be replaced, removed or renamed in that time, and
on every system a change away from write-ahead mode fails with "database is
locked". The server's own
store keeps the file open for as long as it runs, so this changes nothing
for a running server. Tools and tests that create an authorizer and then
replace its database close it first.

A statement that meets a writer's lock is tried again for up to five seconds,
the wait a connection of its own had, counted from the moment the check asked
for it. It then fails the check with the same error. Checks that queue behind
such a wait share it: four checks against a locked database fail after five
seconds in total, not twenty, and each still reads if the lock is gone when
its turn comes. A cancelled check ends its statement, running or waiting for
a lock, so it does not hold up the checks behind it.

After five seconds without a check the authorizer closes the connection and
ends its reading thread, and the next check opens them again. When the
runtime service closes, it closes the connection for good as its last step,
also when an earlier step fails, and the authorizer refuses every later
check. A gateway stop that fails, or that the server ends after its ten
seconds, may not reach the runtime service. It closes the connection all the
same, once the reads already asked for are answered, each of which waits for
a writer's lock for at most five seconds. A close that is cancelled while it
waits leaves the closing to finish, and a later close waits for it. In each
of these cases the policy connection is closed before the database owner
closes. After a stop that completed, the runtime store is closed as well:
the owner is then the last connection and folds the write-ahead log into the
database file. A stop that failed or ran out of time leaves the parts it did
not reach open, the runtime store among them. The owner is then not the last
connection, the log stays beside the database file, and SQLite reads it at
the next open, as for every database in write-ahead mode.

## Shared vault and audio services

Vault REST routes use the core's public `VaultAdministration`, including its
mutation lock, validation, derived indexes and Git provenance. A failed validator
never falls back to a direct file write. Vault change notifications recheck each
connected recipient's current identity and corpus policy before delivery.

REST and streaming voice use the public `VoiceService` and `VoiceSTT`/`VoiceTTS`
adapters. Cloud credentials and endpoints are supplied to an isolated audio
worker; unrelated process credentials and proxies cannot choose an account.
Native ElevenLabs token streaming retains its explicitly configured destination.
Local Whisper/Piper fallback is selected by the product and can be disabled via
`voice.local_fallback: false`. Cancellation propagates, the output declares its
actual audio encoding, and one utterance retains one selected model configuration.
Five focused product/core adapter tests passed; actual microphones and external
voice provider accounts remain separate qualification gates.

## Stop order and the memory review

A stop closes what a conversation still uses last. After the bridges and the
scheduler, `AgentServer` closes the stream sessions (at most 10 seconds; a
turn that is running is cancelled by its session) and then calls the agent's
`drain_memory_reviews` with `memory.vault_reminder.review_stop_grace_seconds`
(5 seconds by default) and `stopping=True`. A memory review that is running
may finish saving in that time. Reviews that have not started are not
started. What is unfinished is cancelled; the drain waits up to 2 more seconds
for it and the server gives the whole step 3 seconds beyond the grace. From
this step on the agent schedules no review, so a turn that still ends while
the gateway closes starts none. The turns that are left stay open in the
session journal. After the next start they are reviewed when their principal
has its next turn: on the same conversation always, and on another one while
the open conversation is among the owner's twelve most recent and its
session row names that owner, which holds for every conversation the gateway
created through its session store (Core `docs/memory-review.md`, "Turns left
open"). Only then follow the last vault commit, the vault services, the
gateway with its execution service (10 seconds), the network state and the
agent. The two steps add nothing to a stop when no session is open and no
review is running.

Each of these steps has its own bound, and a step that times out or fails
does not skip the ones after it. The three steps a memory review can hold
(the sessions, the drain, the gateway) are cancelled at their bound, waited
for one more second and then left behind (`server._within`): a review whose
model call swallows its cancellation goes on as a run of the execution
service, and the gateway's stop would otherwise wait for it however long it
takes. The review itself is gone from the agent when the drain returns, and a
review that finishes after it was told to stop stores no position. The agent's
own shutdown still waits for a model call in flight; the server gives it 15
seconds and exits.

The sessions of the gateway reason through `RuntimeAgentFacade`, not through
the agent. A review belongs to the agent all the same: the facade forwards
`memory_review_scope`, so the agent's drain and shutdown find the reviews its
sessions scheduled.

When the authorization state disconnects a device, the gateway closes what
the device has open (`Gateway._close_device_connections`) and tells the
memory reviews what happened, because the two cases differ:

- The device was refused: it was revoked, or the roster answered that it is
  not an active member (`NetworkAuthState.device_denied_since`). Every open
  session withdraws the device and the gateway calls the agent's
  `revoke_memory_reviews`, so the review of a conversation whose session is
  closed is dropped too. The withdrawal is kept in the agent's store: what
  the device wrote before it is read by no review, also after a restart and
  after the device is active again.
- The roster could not be read. The transports close all the same, but
  nothing was withdrawn: the sessions are told `withdrawn=False`, the reviews
  stay and the turn that was cut short stays open for its review. The device
  finds them when it is back, at whatever epoch the host counts for it then;
  the epoch is counted in memory and starts again at 0 after a restart, and
  the key of a review does not name it.

A review that would start while its device has no current authorization is
refused by the admission of its run and fails; its turns stay open, and the
failure counts like any other (Core `docs/memory-review.md`, "Failures"). A
roster that is down while the reviews of several users come due can
therefore pause the reviews of the store for an hour; their turns get the
in-turn checkpoint meanwhile. A gateway on a Core without memory reviews
closes the device as before.

The host admits a review as a run of its own of the same principal
(`admit_message`, no parent run). Its tool families (`vault`, `vault-gate`),
the list of tools it may call and its request and output caps travel with
that run. Because the run is admitted as the principal's, the review's prompt
is recorded as a message of that principal in the review's child session.
That session is deleted when the review ends: it is not listed, and its rows
stay deleted in the store until deleted sessions are pruned.

Eight tests in `tests/test_server_stop_memory_reviews.py` hold the order and
the bounds of the stop steps with stand-ins, a step that ignores its
cancellation, and the behaviour with an agent or gateway that lacks a step.
Eighteen tests in `tests/test_memory_review_real_host.py` run the real agent
behind the real facade, runtime, gateway and server: the admission of a
review and what travels with it, the refusal for a device without
authorization, the drain that waits for a save, the cancellation after the
grace, the whole `AgentServer.stop`, the agent's own shutdown, and both
revocation paths; with the real authorization state of a network, a roster
that cannot be read, a member that is no longer active, a hard revocation,
and a restart after each; the look for open turns on conversations the
gateway created, and on one whose row names no owner; and a review that
ignores its cancellation at a stop and at a withdrawal. The task runner gives
the server 30 seconds to stop; a disposable run turns the review off (see the
task runner README).

## Automation definition review

Definition writes through native REST and MCP share a transaction with their
revocable durable grants. The grant records the principal, exact definition
digest, audience and durable source scopes. Credential bearers and temporary
App/device leases are never persisted in the grant. Every occurrence resolves
and validates the current grant before Runtime admission or external effects.
DST scheduling and existing occurrence/request IDs remain in the current
scheduler and operational storage.

Historical definitions without a grant remain pending. The owner and, in
**All members** mode, an active member on a verified device can review a shared
definition using `GET /api/automations/{kind}/{id}/authorization` and approve
the exact returned digest with `POST` to the same path. A task bound to a
conversation requires administrative access to that conversation. The usual
`{"digest":"…"}` approves all currently grantable durable sources.
To select an exact subset, send `{"digest":"…","sources":["source-a","source-b"]}`
using IDs from `capabilities.grantable`. An empty array approves the revision
with zero durable sources. The server checks the selection against the
reviewing identity's current catalog. An unavailable source returns HTTP 403
and leaves the previous grant intact. One grant is active for each definition.
A successful approval replaces the previous grant and its selected sources.
A manual start records the requester's current grant before enqueueing. A
different approval acquired after enqueueing cannot authorize that request.
The execution's ACL controls who can read its results and stop it. Device
loans require separate consent and a live device connection.

Kinds are `scheduled_task`, `event` and `workflow`. A changed digest returns
HTTP 409. Disabling or changing a definition revokes the previous authority.
No startup path adopts the installation owner as an automation principal.

An event delivery claimed by the Scheduler drain carries a claim lease
(`OPENAGENT_EVENT_LEASE_TTL_SECONDS`, default 120). The server's event execution
beats that lease for the whole dispatch, from grant resolution and Runtime
admission until the Runtime record is observed, in the dispatcher's own
environment; Core's inner beat only covers the action body. Without it a
healthy turn longer than the lease could be re-enqueued by the lease reaper and
its replay would return the first record of the deterministic run ID.

Pending, unclaimed deliveries may resume after explicit revision approval.
Previously running or claimed deliveries require reconciliation of their exact
run and possible external effects; they must not be requeued as new occurrences.
The revision review API is implemented; the App review workflow and a separately
scoped one-off grant for running a disabled definition remain to be qualified.

## Evidence and remaining gates

Tests run against clean wheels installed outside source package directories.
The installer verifies unique wheel import ownership; old setuptools build
folders cannot reintroduce deleted module copies. Deterministic tests cover
certificate binding, current revocation, per-user replay, catalog ownership,
atomic automation grants, App dashboard registration, background jobs, memory
ACL publication and isolation. The CLI regression suite passed 92 tests.
The final focused installed-product run passed 55 tests and 19 subtests;
the App collaboration reducer passed 19 tests, including trusted destination
and canonical run reconciliation.

The installed transport test runs a real Iroh server and clients, PAKE
registration for Alice and Bob, verified HTTP admission, persisted authorship,
cross-user replay rejection, and App WebSocket registration. Its model provider
is a local deterministic HTTP fixture; this is not a real external provider
qualification. The pinned Iroh 0.35 FFI emits an asyncio debug-thread callback
warning during test cleanup; aiohttp also reports inherited API deprecations.

The installed device test uses two independently enrolled accounts and two
real capability hosts. It verifies six filesystem, editor and shell effects
in temporary workspaces, exact source generation and ledger attribution,
cross-user instance rejection, missing-origin rejection, revocation between
discovery and invocation, and stale references after disconnect. Run it with
`python tests/verify_installed_device.py` from the installed-wheel environment.

The CLI terminal test launches the installed `openagent-cli` in a real PTY,
enrolls through PAKE, connects over Iroh, discovers tools, displays the fixture
answer and exits successfully. Its identity store and HOME are temporary;
the catalog does not inherit an unrelated App registration. Run it with
`python tests/verify_installed_cli.py`. Its compact result is recorded in
`artifacts/installed-cli-verification.json`.

The macOS arm64 App and its host-tool bundle were signed with the existing
Developer ID team, notarized and stapled. Gatekeeper accepts the resulting
App. Its actual packaged executable passed startup smoke and the full Electron
UI test (18.4 seconds on the final core12/product13 snapshot): account enrollment, device capability consent, filesystem writes and
reads over native Iroh, trusted destination rendering, and canonical history
after reload without duplicate messages or repeated effects. Archive and ASAR
digests are in `artifacts/packaged-macos-verification.json`. This isolated GUI
fixture uses Chromium's mock keychain so it neither creates nor accesses the
user's real keychain entries. The host-tools
bundle includes the compiled computer-control sidecar and the Chrome runtime;
the test only operates on its temporary filesystem fixture.

The product support extension retains all nine legacy regression modules and
their helper scripts. The support-only changes through legacy server v0.21.14
are ported into the product extension with their corpus and routing tests.
`python tests/verify_support.py` runs 235 deterministic cases through a real
Runtime and uniform capability catalog with recorded function doubles. The
migrated extension passes 200 and retains 35 already classified failures, with
identical failure-message SHA-256 values and no new failures. These inherited failures
are primarily older reply fixtures predating the human-voice review default.
`tests/support-baseline.json` pins that source and those exact failures;
`artifacts/support-regression-verification.json` records every result. A new
failure or changed failure message fails the driver. This is parity evidence,
not a claim that the inherited support suite is entirely green.

The three model-adapter replay entrypoints (`support_turn_replay`,
`support_resolution_replay` and `support_live_regression`) also enter a
temporary public Runtime before invoking their registered synthetic tools.
Two checks verify catalog dispatch and original exception propagation. Their
external model/guard adapters were not run during this qualification. The older
operational dry-run benchmark scripts are retained for historical comparison;
their private agent assembly has not been qualified as a v1 entrypoint.

The following release gates remain open until separately evidenced:

- Standalone browser and mobile interactive flows. macOS packaged App and
  the installed CLI have the authenticated fixture flows above.
- Real provider API/subscription accounts, audio devices, computer-control
  and Chrome actions. All model-loop evidence above uses a deterministic
  local HTTP provider; the two-account path is transport/API coverage.
- Other-platform installers and signatures. The complete macOS ARM64 updater
  transition is qualified below; equivalent platform chains remain open.
- Migration on authorized copies of real agent data, exact running-delivery
  reconciliation, and coordinated restore after post-migration writes.
- Qualified release manifests and immutable publication in the destination
  repositories. No release, deployment or persistent-agent cutover has occurred.

Server startup now requires a configured native network identity. An embedding
application constructs Core directly and supplies its own identity instead of
using an unauthenticated, owner-assuming native headless mode.

## Updater qualification

`artifacts/updater-chain-verification.json` records a complete native macOS
ARM64 Squirrel chain on an isolated copy:
`0.17.5 → 0.17.6 → 1.0.0 → 1.0.1`. Every archive matches its expected digest;
every installed result passes strict signature and Gatekeeper checks. The exact
public `v0.17.5` archive is the source, while the three destinations are signed,
notarized local release fixtures and remain unpublished.

The earlier timeout was in the acceptance test: it registered
`update-downloaded` on Electron's native updater while the download used the
separate `electron-updater` instance. The listener now uses the same instance
as `checkForUpdates` and `downloadUpdate`. Two complete runs pass in 1.9 and
1.7 minutes. The test also verifies that the source version, `Info.plist` and
`app.asar` remain unchanged. The installed user application was inspected
separately and remains valid, signed, notarized and unchanged. Platform-specific
updater chains outside macOS ARM64 remain open.

### Optional owner report formatting

A dedicated native server can remember one fixed report format. This is
disabled by default. Provision an empty owner-only directory outside the
agent workspace, then set OPENAGENT_REPORT_DIRECTORY to its absolute path,
OPENAGENT_REPORT_OWNER to the registered owner handle, OPENAGENT_REPORT_TENANT
to the network ID and OPENAGENT_OWNER_REPORT_LEARNING to 1 in the trusted
host environment. Enable skills and proposal review. This mode requires
a dedicated executor without project task routing. Include the separate
reports.sqlite database in the host backup and retention policy.

Only private owner requests named “metrics report” or “report metriche”
(optionally followed by a colon and details) qualify. The observer checks
the current owner, active identity and session authorization at qualification.
A completed answer with Period and Source lines (also Periodo and Fonte)
selects a single host-authored instruction for subsequent reports. The check
covers format only. It cannot verify the measurements or prove accuracy.
Model proposals cannot supply the instruction. A failed or incomplete
observed result using the instruction retires the version. An authenticated
host result adapter can submit corrected or reopened outcomes through
OwnerLearning.feedback for runs that used the version. The initial qualifying
example is not a use. Disconnects before terminal observation may leave a
result unassessed. The server exposes no feedback tool to the model.
Remove the enable flag and restart to detach. Keep the directory private.

### Private procedure learning

On a dedicated host with the private report grant, enable
`OPENAGENT_PROCEDURE_LEARNING=1` and proposal-only skill review. Omit
the flag to stop both procedure learning and reuse. No schema migration.
Only unrestricted private native owner requests are eligible. Ambiguous
or unsupported combinations of action and topic in English or Italian
are skipped. A procedure is scoped to the tenant, owner, agent and task
class. The existing report slot is separate.

A successful turn can teach three distinct recognized operations, a
recovered lookup, or a confirmed explicit standing format preference.
Two operations need corroboration by the background reviewer within
30 minutes and within the last 128 pending turns. Only host vocabulary
can become guidance. Names classify operations, they do not prove tool
semantics. No recorded arguments, free-form instructions or executable
actions are installed. Replay checks structure, order and format, not
the factual accuracy of an answer. Instructions remain optional and
do not expand permissions. A failed operation can retire guidance.
The trusted host feedback API can retire a learned version or a version
used in a later run. Supported follow-ups are described below.
Verify with pytest tests/test_procedure_learning.py tests/test_owner_learning.py.

### Corrections in private owner chat

With private procedure learning enabled, a successful recognized task can
receive one direct follow-up in the same native private session, within
ten minutes. The link lives in memory, expires on restart or intervening
requests and is bounded to 128 sessions. Corrections can themselves be
corrected. The host checks owner, scopes, version and successful completion
again. Channel messages cannot create or consume this link. Reply wrappers,
quoted tasks and translation requests are excluded from task matching.

Examples include "No, in tabella", "Too verbose" and "No, prima cerca poi
leggi". Format changes require a matching output. Ordered steps require
matching successful operations. This is a bounded Italian and English
grammar. It cannot verify factual accuracy or infer arbitrary preferences.
"Stop using this procedure" withdraws the version and suppresses older
variants and implicit relearning until new explicit guidance. No new
schema, raw correction text, extra model call, permission or tool is
required by this adapter. Stored guidance remains scoped to the task
class across the same owner's sessions.

### Interpreting owner preferences

The native private follow-up adapter also parses English and Italian
phrases into local semantic roles. It resolves the preferred and rejected
formats separately and normalizes prerequisites to execution order.
For example, "I prefer a grid over paragraphs" selects table guidance.
"From now on compare only after reading the sources" requires evidence
of read followed by compare. No extra inference service, prompt text
or embedding store is used. Only the existing host guidance is saved.
Vocabulary and combinations are bounded. Unknown words, conflicting
topics and unsupported actions cause the semantic interpretation to
abstain. A bare wish such as "I want a summary" is not a lasting preference.

Table evidence requires a Markdown header, separator and populated data
with consistent column counts. Bullet evidence requires distinct bullet
lines with no prose outside them. Brief replies must be 3–55 words and
up to 600 characters. These checks address form, not factual accuracy.
Use tests/test_semantic_corrections.py alongside the owner and procedure
tests. The same owner scope, ten-minute window and withdrawal rules apply.

### Private language review and skill results

The private procedure grant enables one optional classifier after a successful
native owner follow-up that the local parser could not resolve. An explicit
lasting preference, a recognized vocabulary, a recent same-session task and
verifiable output or tool evidence are required. The stateless inference call
uses the resolved model and budget gate. It receives the normalized correction
only, without previous messages, answer, tools or results. The only accepted
reply is a format and/or ordered operations independently supported by host
evidence. The model cannot retire guidance, write prompt text or grant access.
Timeout, conflicting evidence, another turn, revoked permission or a busy
reviewer leave the correction unapplied. There is one background slot per
agent, with no deferred queue. The provider may charge for that call.

In a private native owner chat, ask **Efficacia skill** or **Skill effectiveness**.
The host supplies aggregates for the last seven days, preceding seven days
and older uses by skill and version. At most 50 recent groups are displayed.
The private reports.sqlite library adds owner_skill_results keyed to review_uses.
No prior uses are backfilled. Adherence means the fraction of scored uses with
matching format and ordered steps. Errors and unscored uses are separate.
Corrections can overlap matches. These observations measure structural adherence,
not factual correctness, time saved or improvement caused by the skill.
Run tests/test_skill_impact.py for the local HTTP provider test and lifecycle
and measurement regressions. Provider responses in these tests are scripted.

### Private learned procedure maintenance

With procedure learning enabled in propose mode, the next matching private owner
request checks its topic before prompt selection. No scheduler, inference or
external action is required. In the existing owner library, owner_skill_samples
links new eligible uses to results. Older results, channel traffic, recognized
temporary requests, corrected results, failures and unscored uses do not count.
The latest ten scored uses of the same version in 30 days must span at least
24 hours. Eight or more structural misses pause that version and prevent fallback
to older instructions. A new standing preference or explicit correction can
teach a new version. A match does not establish factual accuracy.

Only exact previous copies of the active body within the same owner and task
class are consolidated. Version records and all individual measurements stay
intact. Restored versions and fixed report templates are outside automatic
maintenance. The private “Efficacia skill” or “Skill effectiveness” query includes
up to twenty recent maintenance events. Pauses are historical events, not proof
that a later version is also paused.

### Rewriting and semantic consolidation

The private procedure library stores only canonical operation categories for
eligible, unrecovered observations that match the requested presentation. The
existing pause threshold still applies. After pausing, a newly tagged automatic
route can be rewritten once if at least eight of those ten uses show the same
route with one extra read, filter or verification. Replay preserves all earlier
steps, order, recovery and presentation. A previously seen target, explicit
preference, untagged historical version, restored version or rewrite is excluded.
A failed replay leaves the pause in place. A later negative outcome disables
the replacement without reviving the suspended version.

The class-level consolidation criterion is adapted from [Hermes Agent's Curator](https://github.com/NousResearch/hermes-agent/blob/95e707d1a2d73f8624480957e192a7bdb4cb6e5b/agent/curator.py)
under MIT (notice in skill_fusion.py). The host uses typed SQLite variants in
place of filesystem edits. Two current procedures for the same action need
three matched eligible uses each in 30 days and at least two common operations
in consistent order covering two thirds of each route. An asynchronous,
tool-free model call sees only canonical task classes and abstract operations.
The model may accept or skip a pair. This uses the configured model grant and
usage accounting. A positive decision stores one shared recipe with per-task
insertions, presentation and recovery. Each prompt still selects only its own
branch, with exact reconstruction required. Version changes or retirement
invalidate the link. Historical decisions remain visible via Skill effectiveness.
No owner text, provider identifiers, tool arguments or model prose are stored
in the route or pair tables. No scheduled task or permission changes.

### Free-form private skill editing

A private owner can ask for a complete Markdown replacement of an active
learned procedure. Use its identifier from the effectiveness report.

- `Mostra skill procedure-compare-campaigns` shows the current prompt.
- `Riscrivi skill procedure-compare-campaigns Parti dalle eccezioni e aggiungi esempi`
  requests a complete rewrite. An empty instruction asks for general improvement.
- `Ripristina skill procedure-compare-campaigns r0` copies the original into a new revision.
  Use r1, r2 etc. to restore another revision on the same base version.
- English verbs are show, rewrite and restore.

Private owner turns can trigger an asynchronous edit every third eligible use
of an edition, with at least three eligible observations in 30 days. Active
consolidation has priority. The configured model receives the prior skill,
abstract observations and an explicit editing instruction if supplied.
Inference uses the owner's existing model grant and usage accounting. A valid
nonempty Markdown body up to 32,000 characters is automatically activated
without manual approval. The editor cannot execute tools. The generated
instructions can change the behavior of future turns within existing grants.
They are guidance, never an authorization. The private library retains each
edition against its exact task and version. Withdrawal or a new base version
supersedes those editions. Explicit feedback and structural corrections still
apply. Free-form responses count as unscored rather than being judged against
the original fixed step order. Fixed report templates, external channels and
scheduled jobs do not receive private Markdown.

### Private skill packages and scheduled observations

An edit can supply a complete `files` object mapping relative names in
`references/`, `templates/` and `scripts/` to text. Omission retains existing
resources, an empty object clears them for the new edition, and restore
copies both body and files. Up to eight files are allowed, 8,000 characters
each and 16,000 total. Storage is transactional in the same private library.
References and templates accompany the selected procedure. Script source
is for inspection only. No files are materialized or run by this feature.
Use `Mostra skill procedure-compare-campaigns` for the index and append a
path such as `templates/report.md` to inspect one item.

With owner procedure learning enabled, startup and scheduled tasks refresh
a separate cache of read phases from up to 1,000 successful scheduled runs
in seven days (25,000 invocation rows) across the tenant’s active task delegations,
including those with a different initiator from the owner. A phase or adjacent pair needs
two distinct successes for the same task and active delegation. Failures
and unknown tools break adjacency. The cache stores a scoped fingerprint,
fixed labels and counts. No task text, tool arguments, results or customer
messages enter the cache. Only children of the corresponding scheduled
operation can receive a hint. Changed definitions and grants do not match.
No replay, retry or change to access rights is performed. The private
`Efficacia skill` report lists aggregate scheduled patterns separately.

### Member conversations and scheduled capacity

With procedure learning enabled, authenticated non-owner members can learn
from successful, observed native turns addressed only to themselves. The
binding rechecks access, context and request fingerprint at completion.
The private SQLite library stores hashes, a classified intent, fixed step
and format labels and a timestamp. It does not store messages or tool data.
Two matching recorded sequences on an intent within 30 days provide optional
guidance for that member. An explicit standing format preference requires
a matching response. The 30-day window governs retrieval, not deletion.
Team runner rows, customer channels, shared audiences, delegated runs and
historical transcripts are excluded. This path does not edit owner skills.

On a host with this binding, operators can set
`OPENAGENT_SCHEDULED_RESERVES=provider:primary=other:standby` (comma-separated
pairs). A scheduled child with the same active grant and pin can use the
reserve when the last qualifying primary outcome within 24 hours was account
unavailability. A successful primary clears the signal. Reserve events never
extend it. This selects once before inference, without retrying any operation
or rewriting task definitions. Manual requests, dry runs and strict-local
execution are excluded. Both models must pass authorization and budget checks.
The private effectiveness report separates scheduler budget skips from other
successes when `OPENAGENT_TASK_SKIP_MARKER` names the host's structured
skip marker. The summary covers scheduled occurrences over 24 hours, excluding
retries. Scheduler status alone cannot confirm a customer outcome.
