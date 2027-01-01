# Using the standalone components

Read [components](COMPONENTS.md) and [agnostic architecture](AGNOSTICISM.md).
Commands below describe supported entry points; this documentation update does
not install, start, publish or migrate a live agent.

## Steering messages

The shared stream carries the unfinished request into a successor when a
follow-up arrives from the same authenticated conversation. Standalone
bridges using native runtime identity submit the exact active run for the
same author and audience. Embedded hosts can use the public
`RunRequest.steer_run_id` contract for the same continuation behavior.

## Inspect the checkout

Use a Python **3.11+** interpreter on PATH (verify with `python3 --version`):

```sh
python3 scripts/workspace.py list
python3 scripts/workspace.py run server -- python3 -m pip --version
```

`list` reads component manifests without starting a runtime. `run` changes to the
component's directory and executes the command after `--`. It is not an installer
or a dependency resolver. Versions in different repositories need not be equal;
use the pinned compatible wheel set, not `pip install -e` overlays in deployed builds.

## Standalone server

Install a verified complete standalone release according to
[getting started](site/guide/getting-started.md) and [build/release](build-and-release.md).
The distribution is `openagent-framework`, the command is `openagent`.

```sh
openagent init ./my-agent
openagent serve ./my-agent
```

`init` creates a new owned agent directory; `serve` starts its configured host.
Follow [configuration](site/guide/config-reference.md) for model/provider setup,
identity and channels. Do not run this example against an existing directory
as an implicit migration. Preserve state, vault, keys, grants and single-writer
ownership when upgrading; see the dated release/restore gates.

Startup composes Core's `media-gen` capability when its catalog row is missing.
Existing disabled, custom and operator-configured rows retain their settings.
Image generation requires an enabled image-capable connection and an authorized
turn. Automatic model selection and recovery belong to
[Core's catalog contracts](https://github.com/openagent-uno/openagent-core/blob/main/docs/provider-accounts-and-backups.md).

## Skills

Use **Skills** in the app to search active skills by name, category, description or
instructions. If your account can edit the library, select **New skill** in the
header or open an existing skill to edit it. The library refreshes when the
agent reconnects. The agent can search, read and write skills through its native
tools when `skills.enabled` is active. Skill files saved from the app carry user authorship. The agent
can read a new skill immediately with the tools. Its cached prompt index refreshes at boot or reload.

For published skills, enable `skills.hub.enabled` and configure
`skills.hub.taps` in the agent configuration. Ask the agent to search those
Git catalogs with `skill_hub_search` and import the chosen folder at the
reported commit. Catalogs are optional and selected by the operator.

## Ephemeral task runner

For on-demand execution (one container or job per task, nothing left running),
use [`apps/server/deploy/task-runner`](../apps/server/deploy/task-runner/README.md).
`openagent-task-run` starts the complete standalone server in a disposable
agent directory, joins it with the first-user invitation, applies optional
REST setup and runs one turn with `openagent-cli ask`, then stops everything.
The scripted building blocks are public commands: `openagent invite
--first-user --ticket-only`, `openagent-cli connect --no-interactive` and
`openagent-cli ask --job-file - --wait-gateway <seconds> --json`. A job file
is a JSON object `{message, setup}`: `setup` is a list as for `request
--batch-file`, applied over the same connection before the turn, so setup and
turn cost one client start instead of two. `--wait-gateway` keeps dialing a
gateway that is still starting, on the same connection to the network, until
it answers or the wait ends; a gateway that answers with a refusal, such as a
rejected certificate, is not dialed again. When `ask --json` cannot reach the
gateway, its error reports `requests_sent`. The runner repeats the job while
that is 0, until `--startup-timeout`; it never repeats a job of which a
request was sent. A setup that the gateway refused ends the run with `status:
setup_failed` and no turn. `openagent-cli request [--batch-file]` still
applies REST calls on their own.

The runner consumes its inputs: configuration, setup batch and message are
read into memory and unlinked before the server starts, and setup and message
reach the CLI on stdin. An input it cannot remove (a read-only Secret volume)
fails the run before any agent turn, so hand inputs over through a private
writable directory; on Kubernetes, an init container copies the Secret into
an `emptyDir` with `medium: Memory` that only the runner mounts.
`--keep-inputs` is for inputs without secrets. The agent's host tools still
run as the server's account and can read what the server holds (agent
configuration, database, sidecar environment): disable `shell`, `filesystem`
and `editor` when a task does not need them and give each run scoped,
short-lived credentials. The runner README has the Job layout and the full
boundary.

## CLI and App

For a connected standalone server, `openagent-cli ask --request-id <uuid>`
correlates the WebSocket turn with its durable run. The JSON result includes
that ID. After a connection loss, `openagent-cli ask-status <uuid> --json`
reads the authorized run without submitting the message again. A missing
receipt means the client has yet to confirm delivery. The `ask` timeout
attempts cancellation only of a matching admitted run and reports its
observed status.

`ask` sends one complete message and waits for its reply, so it opens its
session with `coalesce_window_ms: 0`: the server dispatches the message at once
instead of waiting for a burst of typed parts. The App keeps the server
default (200 ms).

## First-turn warm-up

After start the server imports what the first turn of a process imports and
loads the tokenizer of the agent's model, on worker threads, so the first chat
does not pay for them (about four seconds, and about six more for the first
context measurement when the tokenizer cache is empty). Voice models load
after it. `warmup: {first_turn: false}` in the agent configuration turns it
off; `voice: {prefetch: false}` still turns the voice downloads off. An engine
release without `openagent_core.warmup` is left as it is.

`openagent serve --no-warmup` turns both off for that run without changing the
configuration. It is for a server that answers one request and exits, which
is how `openagent-task-run` starts it: the request arrives as soon as the
gateway answers, so the warm-up would do the turn's own imports beside the
turn, and the voice models would be fetched for a process that ends first.
The measurements are in
[performance-2026-11-17.md](performance-2026-11-17.md#one-task-per-process-2027-01-01).

`serve` ends its process once the server has stopped, so it gives the network
node half a second to drain instead of waiting for every peer to answer the
close frame, which took up to 3.7 seconds of a stop.

Install `openagent-cli` from the same qualified product release. Connect it using
the verified invite/identity flow in getting started; use
`openagent-cli --help` and `openagent-cli connect --help` for the current options.
Do not copy a saved ticket, token or identity into documentation.

The packaged App combines Electron desktop with the shared Expo renderer. For
source development, use the locked Node toolchain and local package manifests:

```sh
cd apps/app/universal
npm ci
npm run web
```

For the desktop shell, from `apps/app/desktop`, run `npm ci` then `npm run dev`.
Use the normal configured OpenAgent identity/connection flow. These source
commands are not signed installers, not a second agent server and not native
device acceptance. Build/check scripts and capabilities are in the respective
package.json files and [client guide](site/guide/client-capabilities.md).

Search the **Scheduled** list by task name, prompt, or cron expression.
Scheduled run details show the run's available summary when its transcript is
missing or the signed-in account lacks access to the linked session. Known
scheduler timeouts include the time limit in the run's error message.

Open custom dashboards from the sidebar. Their header includes the sidebar toggle.

## MCP bridge

`openagent-mcp` serves MCP over stdio and connects to explicitly configured peer
agents. It reads `OPENAGENT_MCP_CONFIG`, an operator-owned TOML path. Start it
from the MCP client's process configuration; it does not replace `openagent serve`.
See [the component example](../apps/mcp-bridge/examples/targets.example.toml)
and [entry point](../apps/mcp-bridge/src/openagent_mcp/__main__.py). Keep actual
identity material outside versioned examples.

## Shared channel bridges

Install `openagent-channel-bridges` with only the required provider extra. A host
implements the public `BridgeTransport`, current actor/audience checks and
delivery binding, then registers the bridge with its existing runtime.
Use [package README](../packages/channel-bridges/README.md),
[protocol](../packages/channel-bridges/PROTOCOL.md) and
[embedding guide](site/guide/embedded-channels.md). The bridge translates events;
it neither forks the agent loop nor creates another vault. Changes go to this
shared package and remain usable by any conforming host.

## Embed libraries instead of the standalone host

Use `openagent-core` directly for a verified in-process Runtime, or its optional
HTTP gateway/SDK for a remote run service. Use independent Tools for capabilities.
You do not need standalone identity, server bootstrap, App or dashboard packages
unless your integration explicitly selects them. Follow the
[Core usage guide](https://github.com/openagent-uno/openagent-core/blob/main/docs/USAGE.md)
and [Tools usage guide](https://github.com/openagent-uno/openagent-tools/blob/main/docs/USAGE.md).

### Stateless chat completions

The standalone server accepts OpenAI-shaped requests at
`POST /api/llm/chat/completions` and `POST /v1/chat/completions`. Both
paths use the same configured model catalog and native subscription routing.
Send the catalog's qualified model reference as `model` in the form
`<provider>:<model_id>`. For clients that append `/chat/completions`, set
the base URL to the server's `/api/llm` or `/v1`.

Configure `OPENAGENT_LLM_TOKEN` on the server and send it as an
`Authorization: Bearer` header from the integration. That token grants
inference only. Under `/v1` it authorizes the exact chat-completions POST.

## Build and verification

`python3 scripts/workspace.py wheel server --output /an/owned/artifact-directory`
uses the product's wheel builder; it does not release the result. Use
[build/release](build-and-release.md) for the full exact artifact set, native
sidecar pins, updater bridges, checksums and qualification. Imported component
workflows are historical until ported to the root `.github/`. Source tests,
closed-wheel tests, signed GUI, external provider acceptance and rollout remain
different evidence levels.

## Large responses over Iroh

The standalone HTTP transport sends Iroh responses in order, allowing a
native write to accept partial data as QUIC send credit becomes available.
The 120-second send limit measures time without write progress. A steady
response can take longer. Clean EOF follows the final successful write. If
a send stalls, the transport abandons that stream with a reset so the peer
can detect the failure.

Both Iroh HTTP ALPNs expose aiohttp's write buffer limits. The default
high and low watermarks are 64 KiB and 16 KiB. A producer that streams
its response can queue one application write past the high watermark
before aiohttp waits for the buffer to drain. Handlers that construct a
single response body still hold that body in memory.

The limit covers send progress in the server transport. Client request
deadlines and the speed of the underlying QUIC path are independent.

When investigating a timeout, identify whether it occurred during lookup,
stream setup or an active transfer. Check the run in the original session
before repeating any action. See [connection recovery](site/guide/gateway.md#connection-recovery)
for the retry limits and [file publication](attachment-preview.md#private-document-exports)
for downloads that become unavailable after a successful transfer.

## Switch agents in the App

After adding an agent, use the avatar rail to the left of navigation to switch
in the same window. Switching opens Chat for the selected agent, including
when a dashboard was open for the previous agent. Hover or focus an avatar
to identify the agent. The rail shows the thumbnail or an initial. Use **+**
to sign in with another invite.
Double-click an avatar on desktop or hold it on mobile to remove its saved
login. Removing a login leaves the agent and conversations on the server.
With no saved logins, the full-screen sign-in form opens.

The desktop app warms saved logins with remembered credentials in the
background. Switching between ready agents reuses their authenticated
connections. Desktop uses one Iroh endpoint for its device identity. Each
agent tunnel keeps its own certificate and can close independently.
A login without a remembered credential may need its password
the first time. The saved login already supplies the username and network.
If an older login lacks a pinned destination, the app looks up that network's
registered agents and offers a choice when several are available. It saves
the selected destination after sign-in.

Set a thumbnail next to the name in **Settings → Agent Identity**. The current
server stores the image as part of the owner-managed identity, and sends the
presentation to authenticated clients. An older server allows the app to
keep the thumbnail on that device until the server is upgraded. See
[bot profile synchronization](site/guide/channels.md#bot-profile-synchronization)
for the provider requirements.

In **Settings → Members → Agent access**, the primary owner controls shared
access. **All members** lets active users signed in on a verified device
manage shared schedules, workflow and event definitions, models, and
provider display names and enablement. The policy applies to existing members
and invitations on that agent. **Owner only** restricts these management pages
to the owner.

A task attached to a conversation follows that conversation's access grants.
Run results follow the execution's access rules. A member can start a shared
automation after approving its exact revision with their own account. An edit
that changes the revision uses the editor's grant and available tools. A chained
automation also needs the same principal's authorization on its target.

The owner manages provider credential custody, connection endpoints, personal
connector configuration, and ownership changes. Each person approves the use
of their own devices and keeps access to their own private sessions.

Use **Transfer ownership** to assign the coordinator agent to another active
username. For federated agents, edit the owner in the coordinator's
**Members → Agents** list. The equivalent remote CLI commands are:

```sh
openagent-cli agent-access show
openagent-cli agent-access visibility members
openagent-cli agent-access transfer-owner USERNAME
openagent-cli agent-access transfer-owner USERNAME --federated-agent AGENT_HANDLE
```

If the agent has no primary owner, the coordinator host operator must assign
one first using `openagent network set-owner USERNAME` (add `--agent AGENT_HANDLE`
for a federated agent). This changes the registered owner without replacing
the agent's handle, keys, or login. It does not move personal provider
credentials to the new owner.

**Models & Providers** includes subscription accounts and provider-reported
usage windows alongside model and provider setup. **Costs** includes both
usage and budget limits. Standalone no longer seeds or runs the legacy
quality scorer, quality digest or cost observability tasks. Upgrade disables
those reserved tasks and keeps their run history and existing custom tasks.
Use private custom dashboards and explicitly granted schedules for domain
observability.

## Composing an installed host CLI

An installed domain adapter can use `openagent_server.host_cli.create_host_cli`
with an explicit `engine_extensions_factory` instead of replacing the stock
`AgentServer` or copying its startup/runner. The factory receives keyword
arguments `configuration` and `agent_dir` and returns public Core
`EngineExtensions`, `None`, or an awaitable of either. Resolution and validation
happen before the stock server is constructed. Exceptions abort startup.

```python
from openagent_server.host_cli import create_host_cli

async def extensions(*, configuration, agent_dir):
    return await host_adapters.authorized_extensions(configuration, agent_dir)

main = create_host_cli(name="example-host", engine_extensions_factory=extensions,
                       excluded_commands=("update",))
```

The returned Click group owns its top-level command and option objects; adding
host options does not mutate the stock CLI or another host group. Context owns
the factory per invocation. Existing server ownership locks, bootstrap, restart
handling, identity, config and channel selection remain stock behavior. Domain
callbacks retain their own grants/data/policy and still use Core's public
capability contracts. Do not load a host factory from remote input or an
untrusted configuration file.
