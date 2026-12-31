# Client Computer Capabilities

The Python identity transport supplies the pinned Iroh binding with an event-loop
adapter that schedules foreign callback cleanup through the owner loop's
thread-safe API. Native callback release preserves normal task cancellation,
context propagation and asyncio debug checks without patching the binding.

OpenAgent can execute machine-bound capabilities on the computer running an
authenticated Desktop or CLI client. The agent itself, its sessions and enabled
modules continue to run on the OpenAgent server; the client is a temporary
capability host while it is connected and has consented to local access.

## Execution locations

Discovery presents concrete destinations such as “Shell — Mac di Alice” and
“Shell — Agent environment”. The model receives an opaque `ToolRef`; internal
source prefixes are not part of the model-facing contract. Resolution never
crosses destinations: an unavailable client call fails instead of falling back
to the server or another online device.

For a private authenticated human ingress, the standalone grants current access
to every consented connected device owned by that same verified human in the
same network. Selecting a tool reference always selects one exact device,
process and generation. Another user's devices are never inherited. Resume
recomputes the grant set from current ownership and connections; a saved session
or offline inventory confers no access. Private mapped Slack/Discord turns use
that same verified network user, with the complete provider audience and mapping
revalidated before tools and publication. Shared channel audiences receive no
personal device grants. Deferred work and agent certificates receive no new
interactive grants. An authorized synchronous child can inherit the parent's
exact leases; it cannot discover additional destinations.

Legacy private Telegram/WhatsApp bridges keep their own principal. To grant one
verified sender access to a native user's devices, configure the explicit
mapping below. Device access is independent of vault/catalog owner trust:

```yaml
runtime_tool_audiences:
  device_owner_channels:
    telegram:
      "155490357": alice
```

The sender must also remain in `channels.telegram.allowed_users`. WhatsApp uses
the same fields under `whatsapp`. The exact bot account/private route, current
native owner, certificate binding and connected device consent are checked again
on every invocation and result publication. This grants device access only;
it never aliases the bridge as that user, changes session ownership, or shares
private device access with a group. Unmapped/unsupported bridge ingress remains
denied; an allowlist alone never confers device ownership. Tool results, status events
and audit entries include the exact execution host.

Core exposes optional interaction grants and generic sources. It imposes no
client/user count, enrollment scheme or sharing policy: hosts can use zero, one
or many clients and supply different authorized topologies through public
contracts. The standalone's same-owner policy is product composition.

## What is local

The official host bundle advertises these machine-bound capabilities when available:

- `filesystem`
- `editor`
- `shell`
- `computer-control`
- `agent-in-chrome`

Agent in Chrome uses a dedicated persistent browser profile; it does not attach
to the user's everyday Chrome profile. Operating-system permissions still
apply. For example, macOS requires Accessibility and Screen Recording grants for
computer control.

Additional local MCP servers may be registered explicitly in
`~/.openagent/user/client-mcps.toml`. Their command, environment and secrets stay
on the device; the server receives only the public MCP catalog and schemas.

```toml
version = 1

[[mcp]]
name = "project-tools"
command = ["project-mcp", "stdio"]
env = { PROJECT_HOME = "/path/on/this/computer" }
enabled = true
```

## Enabling and revoking access

Local control requires one device-level consent. The broker then runs tools
with the OS user's permissions and configured filesystem roots. On macOS,
Desktop can separately request one-time access to a file or directory when
the tool host receives a permission denial.

Desktop exposes the switch and current host status in Settings. The CLI uses:

```console
openagent-cli local-tools enable
openagent-cli local-tools status
openagent-cli local-tools disable
```

Desktop and CLI share the same local consent. Disabling it disconnects the
capability channel, stops new work and cancels active calls best-effort. A local
audit records call identity, target, hashes, timing and outcome without storing
file contents, screenshots or browser secrets.

Both clients also share a single-instance `openagent-capability-host` broker over
the current operating-system user's Unix socket or Windows named pipe. The
broker supervises modules, serializes mutating work, keeps the durable
idempotency ledger and delivers background shell completion events to the
connected client instance. Official host bundles are self-contained per
OS/architecture: the release version and every bundled file's SHA-256 are
verified before Desktop or CLI starts them, so no user-installed Node.js,
Python or `npx` is required.

The gateway accepts `screenshot` as a compatibility spelling for the client
desktop tool's read-only `get_screenshot` action. It resolves that spelling
before dispatch and rejects actions outside the advertised desktop action set
before they can acquire the local write lock. The same rules apply to native
sessions and mapped channels with access to the exact device.

### Tool cards in the chat

The shared transcript records the amount of visible reply text when each tool
call first appears. The App places the card at that boundary and updates it in
place when the result arrives. The server still sends the full canonical reply,
including attachments and rich parts. The App reuses the live positions during
history reconciliation when the canonical reply matches the observed text.
History without recorded positions keeps its durable order.

Tool cards fill the available transcript column whether they are collapsed or
expanded. The cards follow the column width when you resize the window.

The App keeps the message and its selected files together until the uploads
are ready. Retry a failed upload or remove that file to send the draft. A
message with files queues behind the active shared turn so the preceding
execution can finish. A rejected message stays near the time it was sent and
its local delivery notice can be dismissed.

The live response stays visible when the gateway has projected only the
matching input or tools, including during observer reconnection. The
canonical response takes over when it arrives. The transcript's earlier
messages control loads older pages and gives you a retry if a page fails.

On macOS the attachment picker can read the exact file you select. If the
separate tool host is denied a text read, file attachment or directory listing,
Desktop checks whether macOS already allowed the application to read that
item. If needed, the connected Desktop window asks you to select the item
for one-time access. The request returns the read result, denial or expiry
to the tool. An expired or cancelled request closes its selection panel so
the next request can open immediately.
Approving a request doesn't change macOS privacy settings or the host's
configured filesystem roots. The chat attachment picker remains available
when a request can't reach an open agent window.

In the chat composer, attachments stay in the draft for the account and
conversation where you selected them. You can send a message in another
chat while a file uploads, then return to the first chat to send, retry or
remove its attachment.

Shared tool files and completed browser downloads can be offered as session
attachments. The gateway checks the current run and gives the client a
download reference. Iroh request readers pause with the HTTP parser's
backpressure while the multipart handler stages the transfer in bounded
blocks.

When a server-local connector needs to use a file from a connected device,
OpenAgent can request the file through that device's attachment picker and
stage the original bytes without putting them into the model context. This
requires the server's [connector attachment configuration](./connector-operations#files-for-server-local-mcp-tools).

The gateway activates a capability socket after sending its authenticated
registration acknowledgement. Desktop then checks heartbeat acknowledgements
to detect a stalled connection.
A replacement socket keeps its own call state when replies from the previous
socket arrive late. Cancelled calls can release an in-progress file transfer
without closing every tool on the device. Safe retries use the same
authenticated device and the original deadline. For a foreground shell call,
the gateway uses the longer of the normal call timeout and the shell's
execution timeout plus five seconds, up to 600 seconds in total.

Completed assistant replies show their executing model at the start of the
footer, before copy/fork actions and the timestamp. Model and time share the
same muted color, monospace font and size. The canonical transcript exposes an
optional `model` from the message's exact run, so changing the session's model
does not relabel earlier replies. Missing historical model metadata stays absent.

### Recovering the live transcript (unreleased source)

The shared transcript has its own read-only WebSocket, separate from the main
App connection. A healthy main connection alone does not prove that this
observer is still receiving changes. The App now checks both the terminal HTTP
result and observer health instead of leaving an old running snapshot in place.

`/api/collaboration/turns` returns after execution, not merely admission. Its
successful response proves that the exact `session_id` / `request_id` is terminal,
including error or interruption outcomes. The App retires that run's active
overlay immediately and rereads canonical history. Late active snapshots for
the same request cannot reopen it. Other active turns remain live. A terminal
receipt never fabricates a tool result; only authorized history supplies it.
Receipts are bounded and scoped to the observed account/session and grant.

If the final shared snapshot is still missing after 500 ms, the App replaces
only the observer. Current gateways advertise `heartbeat: true` in its greeting.
The App sends a numbered ping after 15 seconds; the gateway refreshes authorized
snapshots and then acknowledges it. A missing acknowledgement after 10 seconds
retires the reader even if its underlying socket never raises `onclose`.
Observer-local ACL revision offsets survive a refresh. Older gateways use a
45-second silent-reader renewal; the authentication greeting also has a bounded
10-second deadline. A long-running tool remains active after reconnection when
the server still reports it active. Recovery never resends a user message,
starts a new run or stops one already executing.

When the main connection returns, the App requests a fresh latest page for
the open v2 conversation. This also covers a previously complete page that
missed an answer while offline. A read from the previous connection cannot
replace that page. Local drafts and native turns in progress are left alone.

Observer failures use content-free diagnostic reasons. Logout/account switching
cancels its timers and prevents an old client or grant from reopening a view.
See the [source and isolated Mac Electron qualification](../../qualification/shared-observer-recovery-2026-11-12.json).

The 12 November qualification used Core beta81. At that revision, deferred
delegation could omit the originating provider call ID from a `run.child`
event. The App opens an authorized child as soon as that link arrives.
The Server beta115 source pins Core beta174.

### Desktop host transport lifecycle

The Desktop bridge binds stdout, stderr, pending responses and cancellation to
the exact subprocess it started. A retired process cannot publish events into a
replacement connection. Concurrent starts share one completed handshake; a
failed handshake retires its executor before returning. Malformed JSON,
non-object frames and invalid response/event envelopes close that transport and
leave uncertain mutations unresolved rather than replaying them.

Cancellation rejects the local wait immediately and sends a best-effort cancel
to the same subprocess. A call deadline also cancels outstanding work; neither
path retries the operation. Durations must be finite and positive and fit
within 24 hours. The compatibility form accepts an epoch deadline within that
same remaining budget and rejects an expired deadline before dispatch.
Transport shutdown waits for the owned subprocess and escalates termination
when needed; it does not stop the shared broker or another client's process.

Development builds prefer `packages/host-tools` in the canonical product
checkout. Older source layouts retain their explicit sibling fallback.
Packaged discovery continues to require the pinned executable and complete
bundle manifest. The [30 October source qualification](../../qualification/desktop-host-bridge-2026-10-30.json)
records the bridge regressions and the remaining installed-product gates.

## Server-originated work

Device access requires a current trusted interactive grant. Desktop and CLI
turns derive that grant from the authenticated native user; supported private
channel turns use the verified audience and explicit owner mapping described
above. A channel allowlist or an online client alone does not create a grant.
The following see server MCPs only:

- scheduled-task firings;
- webhook and event deliveries;
- unmapped, unsupported or shared-audience channel turns;
- automatically started workflows;
- any durable/asynchronous child run spawned from those paths.

There is no default device, last-used device or online-device fallback. A
synchronous delegated child inside the same interactive turn may inherit the
exact client origin; a later durable execution may not.

### Lending a device to one automation

The person who approved a scheduled task (including a loop bound to a
conversation) can lend it one of their own devices, from that device:

- `GET /api/scheduled-tasks/{id}/devices` lists the devices lent to it and
  whether the requesting device is one of them;
- `PUT /api/scheduled-tasks/{id}/devices/current` lends the requesting device;
  `DELETE` on the same path withdraws it at once.

Only the approver of the task's active grant may do this, only with a signed-in
device certificate, and only for their own device. While the device is
connected, the task's firings (and the goal continuations of its turns) see the
device's sources through Core's `DelegatedDeviceSource`; every discovery and
call rechecks that the run is a deferred run of exactly that grant, that the
definition is enabled and unchanged, and that the consent still exists. A
device's own consent and modules still apply, a disconnect ends the loan, and
background shell jobs still need an interactive turn. Without a consent the
behaviour above is unchanged.

## Capability protocol

The client main process opens an authenticated `/ws/capabilities` WebSocket over
the same Iroh Gateway transport as chat and negotiates
`client-capabilities/1`. A host is keyed by the certificate-derived device ID,
its boot-scoped `client_instance_id` and a connection generation.

The desktop registration also reports an optional `platform` from the client
process. The server recognizes macOS, Windows and Linux. Older clients and
unrecognized values keep an unknown platform. This hint filters commands
and helps distinguish the server from the connected computer. It cannot
change a device identity, grant access or establish a browser sign-in.
Keep actions on the observed window and process. If input is unconfirmed,
check that same target before deciding what to do next.

The protocol carries catalog registration/update, heartbeat, tool call/result,
cancellation and artifact frames. Every call has a unique ID, canonical argument
hash and deadline. The local host keeps an idempotency ledger: a completed
duplicate replays its result, while a crash after a possible side effect returns
an indeterminate result and is not silently retried.

A cancelled or timed-out call ends only that call. The Gateway settles its own
cancellations immediately. When the client's deadline stops a mutating call
first, it reports `CLIENT_RESULT_INDETERMINATE` on the same channel.

A running interactive turn's device grants are fixed when the turn starts.
If the capability transport drops, the turn keeps the grants of that exact origin
(device, instance, generation and authorization epoch) for up to five minutes.
The existing tool descriptions remain available. Calls classified as
`read_only` or `idempotent` can wait for that host to register the same tool
contract and can retry with the original call ID and deadline. A `mutating`
call fails before dispatch while the device is offline. If that call's delivery becomes
uncertain after dispatch, the gateway reports an indeterminate result without
retrying. New grants require a live registration. Revocation, a new generation
or authorization epoch, or expiry of the grace period ends the existing grants.

The desktop reconnects if the registration or heartbeat acknowledgement is
missing. Callbacks from a retired socket stay scoped to that socket. The Gateway
acknowledges each authenticated heartbeat and writes the device inventory
summary at most once a minute during steady traffic.

The capability endpoint accepts only a coordinator-issued device certificate
whose public key matches the Iroh peer. Shared HTTP tokens, bridges and
agent-to-agent connections cannot register computer tools. Revoking the device
closes its chat and capability connections and fails pending calls. The server
revalidates already-connected member devices against the coordinator as well,
so a revoke, suspend or delete performed from another process takes effect on
live streams rather than only on the next reconnect.

Older clients remain compatible: they simply never open the capability channel,
so their turns receive the server catalog only.


## Observed background results (source contract)

The next product source uses Core29's optional trusted post-publication
executor hook. An explicit successful `shell_output` result with
`still_running: false` acknowledges only the registered job on the exact
client instance/generation, source, session and current execution context.
This happens after ordinary result authorization and publication; denied or
revoked results cannot consume a completion notification. A delayed duplicate
client-shell event remains acknowledged without reopening the model loop.
The original tool result and transcript are retained.

Unobserved background completions still continue normally. Their internal
reminder is not a new human message and does not prove previous assistant
output was delivered; the final answer must cover the original task on its
own. This source contract does not claim that immutable product60 or a native
client has adopted Core29.


### Native accessibility source candidate (30 October 2026)

The local host facade binds shared computer-control `snapshot_id` results to
the normalized originating account/device principal for their bounded lifetime.
A different account, device or generation cannot use the observation, and
principal release removes the ownership record. The native sidecar remains
authoritative for exact target checks and single use. Repeating an already
recorded idempotency key returns the ledger result without another native
mutation. No document contents or credentials are added to this ownership map.

The candidate Tools surface is `computer_accessibility_snapshot` and
`computer_accessibility_action` (`press`, `show_menu`, `set_value`). These are
registered through normal discovery, not hardcoded client UI buttons. The
source facade was exercised with the actual macOS native sidecar and an owned
AppKit window, including cross-account rejection, Unicode edits and one button
press across an idempotent replay. This is source qualification; published
host-tools dependencies, release locks, installed applications and other native
platforms are unchanged. Rebuild and verify the release artifacts before
claiming installed-product adoption.

## Devices and session details

Session sharing opens from the share icon beside **Participants** in session
details. Its modal supports choosing an active network user or entering an exact
username, granting collaboration and removing existing grants. Session ACLs
remain authoritative; the server checks the current tenant's active native
user directory before granting access. Unknown/suspended users are rejected
without advancing the ACL; stale grants can still be removed. Sharing a
conversation never shares a personal computer.

The agent's own desktop is named **`<Agent name>'s Computer`**, distinct from
connected-device labels. A headless server needs a complete graphical session;
Xvfb plus Chromium alone has no window manager or taskbar. See
[server desktop provisioning](https://github.com/openagent-uno/openagent/blob/main/docs/server-browser-mcps.md).

The App sidebar includes **Devices**, a responsive grid of known computers with
online/offline status and the modules each host advertises. Restarting a client
process does not create a second card for the same certified device. A device
is online here while its consented capability connection is live; opening an
App without enabling its local tools does not grant the agent those tools.
Offline inventory is descriptive and cannot authorize execution.

**Agent computer** identifies the host running the agent. It remains visible
when the host is headless, the desktop is unavailable, or the current login
cannot view it. The gateway uses the installed native desktop helper directly
with the display available to the agent service. The MCP catalog and any tools
shared by connected clients are independent of this path. A host with no
physical or virtual display cannot produce desktop frames.

The primary agent owner can view and control the host desktop. An operator can
set `OPENAGENT_DESKTOP_VIEWERS` in the agent service environment to a
comma-separated list of active network handles that may view the screen.
These viewers can take snapshots and open the live stream. Mouse and keyboard
input require primary ownership. The gateway checks the current certificate
and membership separately from permissions to read chats and browse management
pages.

Session details contain **Participants** (current presence and authors retained
across the authorized session, independently of loaded transcript pages) and **Devices** used by client-tool invocations.
Device-use metadata starts with this feature; it does not claim to reconstruct
older history. The standalone keeps this metadata beside its main database in
`<database path>.devices.sqlite3`; include it in installation backup/retention.
It contains device identities, labels, module names and timestamps, never tool
arguments, file contents or screenshots.

The session and run inspectors include the **Agent computer** entry alongside
eligible connected computers. Client computer requests use the exact tool
references from the capability catalog and recheck the session and device on
every request. Host desktop requests use a separate endpoint and an exact
display on the execution host. Both use the same viewer with live video or
snapshots. Opening either viewer does not start a model turn.

Chat follows new messages and tool cards when the transcript is at the bottom.
Scrolling up pauses following. Sending a message brings the composer and latest
turn back into view. The active agent's name labels the navigation sidebar and
its replies. Named participants keep their own author labels.

A completed turn offers a private fork from its durable text boundary, including
when its final card is a tool. A delegation card uses the authorized child link
as soon as the Runtime admits the child, so you can open the child while it
streams.

Qualified desktop hosts advertise optional `openagent-video/1` support. Their
view receives continuous H.264 video over the authenticated session connection,
with bounded encoding/decoding queues and current authorization on every packet.
Local playback overload can restart only that exact stream at a lower frame
rate (20 to 10 to 5 fps), with at most three recoveries in 30 seconds. This never
replays input; access failures, malformed packets and unsupported decoders remain
explicit errors. A renewed stream revalidates the same tool reference and owns a
new encoder; its previous encoder and decoder are closed first.
The App renews a healthy viewing stream after 270 seconds, before the public
300-second producer limit. Renewal reauthorizes the same exact tool and never
replays pointer or keyboard operations. Pause and close cancel renewal; a
revoked or unavailable destination remains an explicit failure.
Closing, disconnecting, revoking access or a slow viewer stops its owned producer;
no video recording is persisted. Core owns generic stream authorization, Tools
owns capture/encoding/decoding, and the standalone owns identity and transport.
Server-host desktops use the same optional public adapter when their configured
native source passes protocol qualification. No virtual desktop is provisioned.
Older hosts use a screenshot fallback every 500 milliseconds, with at most one
request in flight; its polling stops on close, hidden page or error. Streaming
hosts issue no screenshot polling. Input is
ordered, bounded, and never automatically retried after an uncertain failure.
Consecutive text still waiting behind an in-flight input is coalesced without
changing pointer/shortcut order, so fast typing does not fill the input queue
with one request per character. Ctrl/Command+V uses the viewer's normal paste
event and sends its text to the exact computer, independently of the remote
computer's clipboard.
Modified letter shortcuts send the base lowercase key plus explicit modifiers;
Shift is applied once. Ordinary text input keeps its original case and Unicode.
Escape stays in the focused desktop; it does not dismiss the computer view.
Closing the view cancels pending reads best-effort; a sent input may have already
executed. An offline/revoked desktop is never replaced by another destination.
OS screen-capture/input permission failures are displayed by the view.

A new local chat has no durable session authorization yet. Its details explain
that the first message starts the session, and defer participant, sharing,
device and related-run requests until then. A server-confirmed history entry or
live run clears this local UI hint; it never grants access by itself. Shared
HTTP-run snapshots clear it only when they contain an accepted run. An empty
observation is not a run acknowledgement. Native live frames and authorized
canonical history use the same transition, so a started chat exposes its
participants, sharing and authorized computers without reopening the App.

## Cold desktop helper startup

The App gives its signed, frozen local helper a separate bounded 60-second
initialization budget (routine control replies remain bounded to 10 seconds).
It reports **Starting** while initialization is pending, reads canonical consent
before advertising tools, and retires a helper whose startup deadline expires.
This accommodates cold OS signature checks/imports without repeatedly killing
a still-starting helper. The consent description covers authorized private
sessions/channels and does not imply automatic sharing with group recipients or
background work. Native releases and physical acceptance are recorded separately.
