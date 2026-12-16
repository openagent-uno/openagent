# MCP and capabilities

OpenAgent v1.1 uses one capability catalog for every tool. The model receives
the same opaque `ToolRef` contract whether a capability is implemented by a
Core module, an external MCP server, the host product or an authenticated
desktop client.

**MCP now means only the protocol used to connect external MCP servers.** Vault,
Sessions, Scheduler, Workflows, Events, Models and other OpenAgent domains
expose native capabilities from their own optional modules. They are not
special built-in MCP servers.

## MCP module modes

The host enables `openagent-module-mcp` with one catalog mode:

| Mode | Catalog ownership | Agent manager tools |
| --- | --- | --- |
| `fixed` | Sources declared by the product | No |
| `managed` | Product changes sources through the host API | No |
| `dynamic` | Product plus an authorized agent | Yes |

The former `mcp-manager` is the `agent_tools` surface of the MCP module in
`dynamic` mode. It manages MCP resources only; it cannot install packages or
enable OpenAgent modules.

```python
ModuleConfig(
    surfaces={"service", "agent_tools", "host_api"},
    options={"catalog_mode": "dynamic"},
)
```

A host with a managed capability catalog uses `managed`; its control plane owns connector and MCP
policy. A configured integration can use `fixed`. The standalone full profile uses `dynamic`.

In standalone, agent turns discover the MCP manager only with the host's
catalog-read permission. Each manager operation also checks its own permission.
Use Tool Discovery to find tools available to the current turn. An authorized
shell or connector tool remains usable independently of catalog administration.
Configured sources with a temporary handshake failure can appear as
`temporarily_unavailable` until an exact registration recovers.

## Who shares a connection

Standalone stores a custom MCP on the agent. Authorized members can use
the same installation from different sessions. The same server name on
another agent refers to that agent’s own configuration and credentials.
Access is checked for each member on each call.

An authorized member can ask the agent to add a server using
`add_custom_mcp`. Check the source in the agent’s settings and use the
new tools on the next turn. Removing the source revokes its handles on
that agent. Reconnecting a server with the same name requires fresh discovery.

## Discovery and invocation

The active catalog first returns compact, ranked pages containing names,
short descriptions and opaque references. A large source can be narrowed by
capability words instead of returning dozens of full schemas at once:

```text
tool_search_list_tools(source_ref, query="create adset", limit=10)
tool_search_describe_tool(tool_ref)
```

The second call returns the selected tool's complete JSON schema. Invocation
then uses that exact reference in the same run:

```python
result = await capability_catalog.call_tool(tool_ref, arguments)
```

The registry binds a tool reference to its source, executor, destination,
instance and generation. During an interactive turn, a read-only or declared
idempotent call can wait for that exact device to reconnect and retry within
the original deadline. Revoking the grant invalidates the reference.

MCP results preserve structured content, attachments, errors and metadata.
Every route—agent tools, host API, workflows, PTC and imports—uses the same
dispatcher and authorization checks.

## Changes during a run

Adding an MCP updates the catalog for the next admitted run, including the next
turn in the same session. The current run keeps the prompt and schemas captured
at admission. Removing or revoking a source prevents new calls immediately,
including calls through an older `ToolRef`.

Persistent workflows store references to durable sources and resolve them again
at execution time. Temporary desktop capabilities are never converted into a
durable bearer token.

## Client and computer capabilities

OpenAgent App and CLI may register filesystem, editor, shell, computer-control
and agent-in-chrome capabilities for the verified device. The App also
registers its dashboard tools. The standalone product and
[`openagent-tools`](https://github.com/openagent-uno/openagent-tools) provide these tools.

Starting with host-tools `1.0.0b2`, the editor also exposes `apply_patch` for verified unified-diff edits to one
existing file at a time. The shell exposes `shell_processes` for a structured
process list containing only PID and executable name; command lines and
environment variables are excluded. Both use the same client or server
destination as their parent capability and are discoverable through Tool
Discovery without any new model-facing dispatch path.

An interactive turn can use its granted device tools and pass those grants to
an authorized synchronous child. A supported private channel can receive a
grant through a verified owner mapping. A scheduled task needs an explicit
loan from its approver, and a device disconnect ends that loan. App dashboard
tools stay bound to the originating App connection.
See [Client Computer Capabilities](./client-capabilities.md).

The standalone full profile also registers `filesystem`, `editor` and `shell`
for the server workspace. These are durable product-owned destinations and are
therefore available to Telegram and automation when authorized. They operate on
the machine running `openagent`, never on a connected user's computer. Configure
them independently:

```yaml
server_host_tools:
  enabled: true
  tools: [filesystem, editor, shell]
```

To let channel and scheduled runs control a browser or graphical desktop on
the agent host, add `agent-in-chrome` and/or `computer-control` to that list.
These tools use the same OpenAgent Tools sidecars as App and CLI, but run on the
server with their own persistent browser profile and exact host destination.
The browser requires an installed Chrome/Chromium and Node sidecar runtime;
desktop control requires a graphical session and the native sidecar. For a
dedicated, already provisioned browser profile:

```yaml
server_host_tools:
  tools: [filesystem, editor, shell, agent-in-chrome, computer-control]
  browser:
    profile_dir: /srv/openagent/agent/agent-in-chrome/server-profile
    cdp_port: 18802
    chrome_binary: /usr/bin/google-chrome-stable
    # Set only when a separate service owns this exact profile and CDP port.
    external_supervisor: true
```

The operator must provision the sidecars and display on the host. These tools
can inspect screenshots and interact with page controls, including controls
that are absent from the page's ordinary DOM. Sites may still require a person
to complete an interactive verification; browser control does not guarantee
access through every site challenge.

Set `server_host_tools: false` to run a session-only server, or list only the
tools the deployment should expose. At startup the server adds a catalog row for
each selected tool that has none, so a fresh database exposes the default
workspace tools immediately. Existing rows, including disabled ones, are kept. The shell subprocess receives runtime safety
and sandbox policy but does not inherit channel or provider credentials.

## Tool Discovery

Tool Discovery is an optional Core module. When its `agent_tools` surface is
enabled it contributes capability discovery and the framework rules that require
the model to:

- discover before declaring a capability unavailable;
- use exact catalog references and the correct destination;
- prefer canonical structured tools over shell workarounds;
- track long-running work and verify results before claiming completion;
- avoid bypassing services through direct database or filesystem writes.

The standalone full profile enables it. A minimal product can omit it and expose
only a small fixed native catalog.

## Optional Meta Ads package

OpenAgent Tools `v1.0.0-beta.2` publishes the optional
[`@openagent-uno/meta-ads-mcp-server`](https://github.com/openagent-uno/openagent-tools/releases/tag/v1.0.0-beta.2)
package. It preserves the upstream catalog and adds
`meta_ads_upload_ad_video`, including conversion of ordinary Google Drive share
links to a direct download URL accepted by Meta.

Write operations remain opt-in with `META_ADS_ENABLE_WRITE_TOOLS=true`. With
that flag enabled the source exposes 55 tools, including image and video upload;
without it the write tools stay absent. Video upload returns a `video_id` that
can be polled with `meta_ads_get_ad_video` before it is used in a creative.

Install the release asset into an immutable deployment directory and configure
the MCP source to execute its `meta-ads-mcp` binary. Pin the asset digest from
the release manifest instead of resolving an npm package dynamically at service
startup.

## Shared connector implementations

Official provider integrations and registry MCPs appear in the same standalone
marketplace, but a connector implementation does not require an external MCP
process. The shared Go adapters execute on each product server; Python hosts
use a local runner and can expose an MCP surface through an authorizing factory.
Core receives the same bound capability contract in either case.

See [using connectors](./connectors.md), [component ownership and data
flow](./shared-components.md), and [current release gates](./connector-status.md).
Provider credentials and product permissions are not shared merely because
the implementation or OAuth app registration is shared.
