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
are reported. Audio/video and capability registration retain the native protocol.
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

New conversations keep their placeholder through technical commands such as
`/model`. The first meaningful request supplies a compact word-boundary title;
the same rule repairs older session-id or slash-command titles and persists the
change so every connected client receives it.

Explicit withdrawal clears chat and run transcript projections even after a
socket disconnect or before the first snapshot. History reads, pagination and
search anchors are fenced across revocation/regrant and account resets, so a
delayed response cannot restore the previous grant's text. A temporary network
disconnect retains the transcript until the server confirms access again.

Run the shared protocol and transport tests with
`node --experimental-strip-types --test common/__tests__/collaboration*.test.mjs`
after installing Desktop dependencies, and type-check the service normally.
