# Shared-session client

`universal/services/collaboration.ts` exports an account-bound
`CollaborationClient` for the additive OpenAgent shared text API. It supports
web, React Native and Electron transports without host-specific identity data.

```ts
const shared = new CollaborationClient(authenticatedLoopbackOrigin);
const unsubscribe = shared.subscribe(() => {
  render(shared.snapshot(sessionId), shared.presence());
});
shared.observe([sessionId], { kind: 'session', id: sessionId });
await shared.sendTurn(sessionId, requestId, 'Adjust the answer', 'steer');
await shared.sendTurn(sessionId, commandId, '/model auto');
await shared.stopTurn(sessionId, requestId);
// On logout / account change:
unsubscribe();
shared.dispose();
```

Keep request IDs stable across transport retries. Aborting the HTTP signal only
detaches that request; stopping execution requires `stopTurn`. Snapshots replace
their predecessors and retain their authors. Disconnect/revocation discards live
caches; reconnect re-observes the current views without resending a turn.

The gateway must support `/ws/collaboration` and `/api/collaboration/*` and the
user must have the relevant session ACLs. App 0.18 discovers the API on connection
and uses shared requests for native typed chat, steering, model changes and session
commands. A 404/405 keeps compatibility with older gateways; transient failures
allow another discovery read. The observer retries once after 1.5 seconds
and can try again on reauthentication. Only discovery is retried.
Audio/video and capability registration retain the native protocol.
Finish an active media turn before switching transports.

The root observer follows chat/history and focused run/workflow/schedule/event
views. Names and presence initials appear in the composer and history; Share
session lets its native owner add/remove collaborators by username. Corrections
and regenerations append authorized turns rather than truncating shared history.
Reopening observes the existing run; it never resends the user's input. Canonical
run IDs reconcile replay, and command history survives the live replay window.
Integrations may resolve actual avatar images from their own user directory.

When the shared gateway rejects a typed request, **Retry** on its transcript
row reuses its request ID, text and uploaded attachment references. A lost
response triggers an authorized read of that run. **Check delivery** repeats
only that read. Each account and chat keeps its interrupted rows across
reconnects. The desktop and web renderer can also recover them after a reload
within the same tab. Native keeps them in memory. Acceptance, dismissal,
withdrawal of access and sign-out remove the corresponding recovery data.
The **Retry** and **Check delivery** buttons fit their labels. In narrow
chats the controls wrap so that the status and dismiss button stay clear.

An unconfirmed message always starts with **Check delivery**. If that
explicit check returns 404 and the connected gateway advertises
`durable_turn_replay: true`, the app offers **Retry** for ordinary messages.
This offer expires on reload. Choosing **Retry** checks the capability and
receipt again. Only another missing receipt allows the same ID, text and
uploaded file references to be queued behind any current work. A late
receipt reconciles the turn without sending it again. Slash commands,
older gateways, connection failures and inconclusive reads remain check-only.

History reconciliation retains a turn's reported error when canonical history
has arrived with only its user input. If a final answer repeats that error
verbatim or with the gateway's `Error: ` prefix, the app shows one row for that
run. Partial replies and distinct failures remain visible. Native clients
apply the same rule to adjacent response and error frames in a single session,
both live and during replay. This changes presentation only.

A run can finish after the live observer closes. For the selected conversation
with v2 history, the app checks the latest page for unanswered inputs by run
ID, even when a later turn has already answered. A partial response from a
closed observer remains visible while awaiting the canonical reply or an
explicit failure. A session update triggers a fresh history read. If the
gateway sends no update, the idle conversation gets
up to six checks over twelve minutes. Checks stop when the reply appears, the
user changes conversation, or access is withdrawn. Recovery never sends the
prompt again. The server supplies the authoritative message content.

An acknowledged send or a newly completed turn requests a fresh tail even
when an older read is still in flight. Late responses from superseded reads
are ignored. If a terminal receipt is missing from the idle observer after
500 ms, the client renews the read attachment. Recovery also covers a page
filled entirely by tools and a confirmed input still absent from the first
history read. The separate authorized command history is reapplied on page,
search and tail refreshes and cleared when access is withdrawn.

Interleaved pages can include `transcript_after` on a stored user or tool row.
These additional rows share their anchor's session, run and ordinal. The
renderer displays compact tool and delegation cards and labels cancelled,
interrupted or failed responses, including an outcome with no published text.
Nonempty assistant text marked `status: complete` and `completeness: partial`
keeps its position before the next tool. Only the terminal outcome ends
recovery, whether it contains a final fragment or just the status.
Those rows never create cursors, edit or branch targets, or detail requests.
Older gateways can omit them. The app cannot reconstruct unpublished cards
or outcomes from a closed connection.

While paging, the renderer checks interleaved fragments against the full
published answer. It restores missing prose from that answer and uses the
whole answer if a fragment conflicts or media coverage is incomplete. Copy
still uses the full reply. Tool identities are scoped to their run. Native
voice and legacy replay use the turn ID when available, otherwise only the
current open input can match. Repeating a completed prompt starts a new turn.

The observer skips local drafts until the gateway confirms creation. To
preserve this distinction after reloading an empty chat URL, web and desktop
keep up to 32 draft IDs per account in tab storage. The marker contains no
message text and grants no access. Server confirmation, explicit withdrawal,
deletion and logout retire it. A deep link without a matching marker follows
the usual access checks.

New conversations keep their placeholder through technical commands such as
`/model`. The first meaningful request supplies a compact word-boundary title;
the same rule repairs older session-id or slash-command titles and persists the
change so every connected client receives it.

Explicit withdrawal clears chat and run transcript projections even after a
socket disconnect or before the first snapshot. History reads, pagination and
search anchors are fenced across revocation/regrant and account resets, so a
delayed response cannot restore the previous grant's text. A temporary network
disconnect retains the transcript until the server confirms access again.

The client masks explicit credential disclosures in assistant prose on
display and copy, including existing history, unfinished quoted values and
text split by tool cards. It applies the filter to loaded text after tool
placement. User input, fenced examples, stored messages and tool offsets
are unchanged. This display safeguard cannot identify every secret, including
an unlabeled value or a label outside the loaded history. It does not remove
a credential from storage, exports or the transport.

Run the shared protocol and transport tests with
`node --experimental-strip-types --test common/__tests__/collaboration*.test.mjs`
after installing Desktop dependencies, and type-check the service normally.
