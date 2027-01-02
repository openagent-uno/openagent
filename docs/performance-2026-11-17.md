# Loading and responsiveness qualification — 17 November 2026

Profiling covers Core, standalone server transport and the app. Results below
are scoped measurements; no universal 3× improvement is claimed.

## Follow-up qualification — 19 November

Core beta140 adds fresh batched operational visibility checks, used by Server
beta89 during history snapshot capture. A 50,000-row explicit-grant SQLite
fixture measured 15,125 ms to 593 ms (25.51×), and 250,001 to 251 authorization
reads, preserving IDs, order and digest. Owner-only capture stayed approximately
183–185 ms. Revocation, cursor and principal isolation regressions pass. This
measurement excludes client rendering and transport.

App beta69's retained numeric buffers and finer graph grid measured 5,841 ms
to 2,261 ms in five alternating paired trials against the original implementation:
2.58× for 168 exact ticks on 5,000 nodes, with an identical layout hash.
Dragging, pinning, replacing/reordering nodes, boundary resizing and independent
arrays retain exact reference behavior. This paired result supersedes the older
single graph comparison below; the graph's 3× target remains unmet.

The settings follow-up fixes a correctness race: after PATCH, a fresh GET could
join an older pre-write GET. The shared mutation lifecycle now invalidates that
pending read and retains error/deadline behavior. The existing 180 ms mocked
network floor remains; no new settings speedup is claimed.

Publication, signed native acceptance and deployed adoption of these candidates
are separate from the source and controlled measurements above.

The public installed Server beta89 handler was also compared against the prior
Server beta88 capture function on the same neutral 50,000-row fixture. Two trials
per case measured explicit-grant first pages at 18,672 ms versus 633 ms, with
identical items/order/digest and fresh revocation checks. Owner-only first pages
measured 190 ms versus 185 ms. This is an installed Python/SQLite measurement,
not an end-to-end field or universal improvement claim.

## Original measurements

| Path | Before | After | Evidence boundary |
| --- | ---: | ---: | --- |
| Provider first card, delayed quota fixture | 4929 ms | 129 ms | Electron navigation/network/render |
| Settings configuration load | 300 ms, 4 reads for two callers | 180 ms, 2 reads | Deterministic real store, mocked network |
| Coordinator authorization, 8 serial RPC | 460 ms, 8 dials | 141 ms, 1 dial | Controlled latency, real CBOR client |
| Coordinator authorization, 8 concurrent RPC | 202 ms | 61 ms | Same harness, 8 fresh roster checks |
| Provider budget checks, 100k ledger rows | 706 ms | 117 ms | Real Core SQLite, 24 concurrent checks |
| Context report event-loop heartbeat delay | 460 ms | 7.6 ms | Complete 2000-run report, identical digest |
| Repeated unchanged idle collaboration | 9 reads | 3 reads | Actual client/store with deterministic API |
| Turn rail, 20k prompts / 119 deltas | 489 ms CPU | 0.22 ms CPU | Pure extracted derivations, identical result |
| Tool placement, 6000-row transcript / 119 deltas | 2113 ms CPU | 240 ms CPU | Pure extracted derivations, identical result |
| Graph cold layout, 5000 nodes | 6108 ms | 3142 ms | 168 exact ticks, identical layout hash |

Provider loading no longer waits for account quota or usage enrichment. Active
GET reads share work without retaining responses, and response deadlines cover
body parsing. Settings drafts retain unsaved changes across refreshes and reset
when switching account. Idle collaboration does not reload unchanged history;
failed recovery stays dirty and retries. Turn-rail derivations retain complete
indexed navigation while avoiding reconstruction on every assistant delta.

Core owns the subscription/catalog/budget contracts and asynchronous context
report. The report still accounts for the full history; its work moves off the
host event loop through the shared persistence worker. Authorization must be
rechecked after awaited report reads. No permission-result cache is introduced.

Real Iroh coordinator/member/device HTTP checks passed: a pooled connection
serves independent live checks, revocation denies access, regrant works and a
coordinator outage fails closed. A separate real Electron enrollment/tool-loop
flow passed with the exact public native host bundle. These are local wire
qualification, not measurements of a remote deployment or physical phone.

Cold model-catalog JSON decoding remains a separate cost: about 2 ms for
1.24 MB and 17 ms for 12.4 MB in the controlled fixture. The graph case has
not met 3×. Timing below a millisecond for Core session list/read and model
catalog does not justify speculative caching or changes to history semantics.

An earlier 6000-message Electron performance fixture opened the rename dialog
by clicking an already selected session. Its frame timings do not qualify the
visible transcript path. The corrected App beta64 Electron fixture passed twice;
the separate pure derivation benchmark above remains valid.

A real tool-heavy session returned a 2.08 MB compressed response and took
7.16 seconds cold, about 3.77 seconds on a repeated read. Most decoded text was
linked tool output duplicated in message parts. App beta64 requests the opt-in
`tool_details=deferred` projection from Server beta85/Core beta135: collapsed
linked tool messages retain attachment bindings, invocation identity and summaries;
full content is fetched through the existing authorized detail endpoint on each
opening. Default/older clients retain full messages. Stored history is unchanged.
The real before/after remote timing still requires live qualification.

A separate operator-only read benchmark used three private snapshot sessions
with legacy envelopes of 12–31 MB. The isolated transcript projection measured
roughly 40–175 ms in the candidate. This excludes authorization transport and
client rendering and does not establish a 3× improvement in initial session
opening. Complete projection and input decoding remain measured follow-up work;
streaming gains above must not be presented as initial-opening speedups.

## Installed remote history qualification — 18 November

The official, signed macOS arm64 App beta67 was installed with the existing
profile and connected to a live Server beta87/Core beta137 host. Six renderer
reloads of the same canonical conversation retained three assistant messages
and 55 linked tool invocations, without reading legacy runs. Tool detail opening,
closing and reopening passed; a separate bounded chat returned the expected
answer with no tool invocation. The named subscription connection probe passed
twice. No stored message or tool result is included in these measurements.

Three alternating paired trials measured navigation to the first visible
assistant after the complete expected message/tool projection was present.
The baseline removed only `tool_details=deferred` from the same read request;
host, installed client, profile, authorization and conversation stayed the same.
The probe was installed before navigation and removed after every trial.

| Trial | Full linked output | Deferred linked output |
| --- | ---: | ---: |
| 1 | 4,347 ms | 888 ms |
| 2 | 11,969 ms | 987 ms |
| 3 | 18,781 ms | 1,031 ms |

The medians were 11,969 ms and 987 ms, a 12.1× improvement for this remote,
tool-heavy history. Network time dominated and varied substantially: the full
message response transferred about 2.08 MB, while deferred reads transferred
about 22 KB plus an 8.9 KB anchor page. These field measurements qualify this
history path. They do not establish that initial enrollment, settings, graph
layout, every session or every client improved by at least 3×.

## Large Memory graphs and reconnecting lists (2026-12-02)

App beta 69 indexed exact repulsion pairs. Dense cells could still generate
quadratic work, and the canvas redrew while the layout was idle. Graphs over
4,096 nodes now use nearby cell centres for repulsion. Small graphs retain the
exact layout. The canvas stops requesting frames after settling, skips nodes
and edges outside the viewport, and resumes for interaction, focus or data
changes. Identical refreshed graph data preserves the existing layout.

On an Apple Silicon Mac, 12 ticks on a synthetic dense graph of 12,587 nodes
and 25,174 edges took 3,295 ms with the beta 77 simulation and 58 ms with the
new one. This measures layout CPU time. The Electron regression also opens a
vault-sized graph and navigates back to Scheduled.

Scheduled, Events, Workflows and Memory reload on reconnection while focused.
Failed reads keep the current account snapshot and surface errors. Read-only
requests may retry a transient transport error once within the original time
limit. Changing the account or loopback discards late results.

## Repeated CLI commands against a running server (2027-01-01)

Every CLI command starts its own network node with the device identity. Two
things made a command slower than its work:

- The server keeps the last working path to that identity for several seconds
  after the process has gone. A command that came back from another UDP port
  was answered on the old one first, so its first connection fell back to the
  relay. Against one running peer, connections from a new port each time took
  0.3 to 1.0 seconds, and from the same port 1 to 7 milliseconds after the
  first.
- At exit the node waited for its connections to drain: 1.0 to 1.4 seconds
  measured, although the peer had the close frame within a millisecond.

The CLI now prefers one IPv4 UDP port, chosen once and stored in `device_port`
next to the device identity, and a one-shot command that exits gives the drain
0.1 seconds. The port is a preference: two commands at the same time, or
another program on the port, leave the second node on a free port, as before;
nothing reports which port a node got, so delete `device_port` if the stored
port can never be bound on a machine. IPv6 keeps a port chosen at start. The
interactive client, the terminal and interactive `connect`, which starts a
second node in the same process, still wait for the whole drain.

On a 16-core Linux host, with a scripted model, one server and twelve
`openagent-cli ask` commands with one second between them, each in a new
session. Both changes together, with a drain limit of 0.2 seconds:

| CLI | Median | Mean | Slowest |
| --- | --- | --- | --- |
| 1.1.17 candidate before this change | 2.91 s | 3.20 s | 7.13 s |
| With the preferred port and the bounded exit | 2.11 s | 2.11 s | 2.84 s |

All 24 commands exited 0. The bounded exit accounts for most of the median;
the port removes the relay fallback, which is also where the slowest command
of the first row spent its time. A second pair of runs, with the shipped
0.1-second limit and other work on the host, shows the fallback more often:
seven of the twelve commands of the old CLI took 6.5 seconds or more (median
6.6 s, slowest 8.2 s) against a median of 2.3 s and a slowest of 3.4 s.

## One task per process (2027-01-01)

`openagent-task-run` starts a server, sends it one task and stops it. Traces
of such runs, with a scripted model so that only the product is measured,
showed two costs that belong to a long-lived server:

- The first-turn warm-up started when the gateway did, so it imported the
  modules of a turn beside the turn that was already running: the answer left
  0.6 to 1.1 seconds after the model finished, against 0.1 seconds without
  it. The voice models were then fetched for a process that ended first.
- At stop, the network node waited for its connections to drain: 0.5 seconds
  in two runs of six and 3.7 seconds in the other four, with no client
  connected any more.

`openagent serve --no-warmup`, which the runner now uses, leaves out both
warm-ups for that run. `serve` ends its process after the server stopped, so
it now gives the drain of the node 0.5 seconds; a server embedded in a
process that lives on still waits for all of it.

On a 16-core Linux host, in a container with compiled bytecode, whole runs of
one scripted task (start, join, setup of one provider and one model, one
turn, stop):

| Runner | Runs | Fastest | Slowest |
| --- | --- | --- | --- |
| Before, default configuration | 2 | 9.9 s | 11.5 s |
| Before, both warm-ups turned off in the configuration | 6 | 8.1 s | 11.7 s |
| With `--no-warmup` and the bounded drain | 6 | 7.5 s | 8.2 s |

The memory reminder was off in the last two rows. A third run of the first
row failed at setup and is not counted.

## Authorization reads on a kept connection (2027-01-01)

Every session authorization opened its own read-only connection to the
operational database: a new thread, a file open and a parse of the whole
schema before the first row. The authorizer now keeps one read-only
connection and reads each statement to its end in one step on a single
thread. The coordinator's device lookup is executed and fetched in one step
as well. No permission result, row or device state is cached, and no page of
the database: each check still reads the session, its grants and the device
roster from the files when it runs, and still checks the device at its start
and at its end. On Windows the connection is opened for every check, as
before.

One thousand sequential checks on a real operational database (a Linux
virtual machine on a desktop computer that was running other jobs, median of
three rounds, two runs):

| Check | Before | After |
|---|---:|---:|
| Owner reads a run, device check stubbed | 2.09–2.21 ms | 0.20–0.22 ms |
| Owner publishes a run, device check stubbed | 2.34–2.43 ms | 0.39–0.40 ms |
| Owner reads a run, live device roster | 2.50–2.57 ms | 0.40–0.42 ms |
| Owner publishes a run, live device roster | 2.81–2.87 ms | 0.58–0.60 ms |
| Device lookup alone | 0.16–0.17 ms | 0.09 ms |

A traced five-message chat against a scripted model, on a running server
with a connected client on the same machine, made 104–109 authorizer calls
for a plain message and 154–159 for one with two tool calls. Their summed
time per plain message had a median of 375 ms before and 240 ms after (two
chats each, eight plain messages each, beside another test run on the same
machine). The first two messages of a chat fall in the two seconds after the
first check, when the connection is opened for each check (314–531 ms);
the later plain messages took 115–166 ms. The median session read fell from
5.0 ms to 1.7 ms, 35–40 per plain message. The median device lookup fell
from 0.83 ms to 0.37 ms. At 153–164 per plain message on the shared database
connection, device lookups are now the larger share. Summed times count
overlapping checks twice, so they bound the cost and do not state the delay
of a message.

A database locked by a writer costs the waiting checks what it did: four
concurrent checks failed after 5.0 s in total before and after, and a check
asked 0.05 s into the lock, behind a cancelled one, was answered within
0.1 s of the lock's release in both.

After every statement the connection gives up the pages it read, which adds
about 2.5 µs to a one-row read (4.6 µs against 2.0 µs in a bare loop).
Before every statement it looks at the database file, its write-ahead log
and the log's index (6.5 µs, against 1.0 µs for one file status) and is
opened again when they are not the files it opened: see "Session
authorization" in `runtime-and-verification.md`. Opening costs about 1 ms on
this schema. For two seconds after the first check and after every change of
the database file the connection is opened once for each check, which is
what every check did before. The table is a participant with a grant
publishing a run, device check stubbed, same machine, one fixed hash seed
(the number of statements of this check depends on it):

| Milliseconds per check | Connection per check | Kept connection |
|---|---:|---:|
| Two seconds after the first check | 2.1–2.4 | 1.8–2.3, opened for each check |
| Write-ahead log, nothing written | 2.23 | 0.75 |
| Write-ahead log, after a commit | 2.2–2.8 | 0.73–0.79, not opened again |
| Write-ahead log, a commit every 100 ms | 2.27 | 0.75, not opened again |
| Write-ahead log, two seconds after a checkpoint | 2.2–2.7 | 1.5–1.6, opened for each check |
| Write-ahead log, from two seconds after a checkpoint | 2.3–2.4 | 0.69–0.73 |
| Rollback journal, nothing written | 2.35 | 0.73 |
| Rollback journal, two seconds after a commit | 2.2–2.4 | 1.5–1.6, opened for each check |
| Rollback journal, a commit every 100 ms | 17.9 | 1.70, opened for each check |

In write-ahead mode, which the operational database uses, a commit does not
touch the database file and the connection is kept through it. It is opened
once more at the first commit after a checkpoint that left the log in place,
because that commit starts the log over, and not after a checkpoint that
emptied the log. With a commit every 100 ms in rollback-journal mode one
commit of the connection-per-check run was refused as locked.
In two traced twelve-message chats on a running server the policy connection
was opened 48–49 times for the first message (the two seconds after the
first check), 2–3 times for a later plain message (13 for one of sixteen)
and 11–59 times for a message with two tool calls, whose writes are followed
by a checkpoint and the two seconds after it. Before, every one of the 40–59
session reads of a message opened its own.

Regression tests (`tests/test_runtime_policy_connection.py`,
`tests/test_live_device_lookup.py`) cover a grant removed by another
connection and by another process, a reader that stops at the first row, a
statement that opens a transaction, a write through the connection, checks
that overlap a revocation, a database file renamed into place, a missing
database, a schema changed by a writer, a statement that fails and one that
fails while fetching, a locked database, cancellation of a running, a
lock-waiting and a queued check, closing with checks in flight and from
another thread, a close that runs out of time, checks after closing, an idle
and a dropped authorizer, and one database open for twenty checks. They
compare the kept connection with a connection opened for the check after
the database file is overwritten or renamed into place, after its log is
overwritten, renamed into place, emptied or removed, and after the log's
index is removed or renamed into place (the index is overwritten only
together with the other two files), with the log folded or not. While
another connection of the process stays on the database, the comparison is
with a connection opened in that process. When the kept connection is the
only one, it is with a process of its own, first while the kept connection
is still open and then after it has been closed, when nothing else is on
the database. They do the same after changes that nothing outside the files
shows: a log written over in place with an earlier copy of the same length,
near its start and 150 frames in, a database file written over while its
size and times are held still, and a second write through a memory mapping.
They check that every statement gives up its pages, also one that found no
row and the later ones of a check, and that a connection which cannot give
them up fails the read. They check that twenty looks leave the process's
locks and its count of descriptors as they were: another process is refused
the write lock during the owner's transaction, in write-ahead and in
rollback-journal mode. They cover a log that is gone, two logs that differ
in the checksum of their last frame alone, a file with the same number on
another device, and a file that could not be looked at. They cover the two seconds counted
on the process's own clock (file systems whose clock is behind or ahead, an
idle reader), each of the file's size and times on its own, a file put in
place while a statement runs, and the host without a time that moves with
every write. They run the authorizer behind the gateway's own device check
against a real roster.
`tests/test_runtime_service.py` closes a real runtime service
and stops a real gateway: the policy connection is closed last, after parts
that still ask it while they stop, also when a part fails to close or the
stop runs out of time.
`scripts/qualify_policy_connection_mutations.py` lists 72 source mutations,
among them a statement left open, rows remembered between reads, pages kept
from one statement to the next, a file written over in place that is not
noticed and a cancelled check that is run anyway, and checks that each fails
a test.
