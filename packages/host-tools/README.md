# Standalone host-tools composition

This package preserves the published `openagent-host-tools` command, Python API,
identity/configuration locations, durable consent and broker protocol. It composes
`openagent-capability-host` with the independent filesystem/editor/shell/device
packages. Their implementations and native source files have one owner in
`openagent-tools`; the generic host is in `openagent-core`.

Individual MCP commands are owned by the corresponding tool package. The legacy
`openagent_host_tools.mcp_server` module remains a forwarding dispatcher. Product
packaging obtains native sources through `openagent_device_tools.sidecar_source`
and keeps the existing signing identifiers. Sidecar integrity verification uses
the explicit product bundle version, independent of the device package version.

Validated during extraction: existing suite 87 passed, 2 skipped; clean wheel
installation outside repositories 35 passed, 1 Windows-only skip. These checks do
not qualify signed installers, updater transitions or real OS interaction.

Host composition can explicitly select its built-ins with
`CapabilityHost(builtin_names=("filesystem", "editor", "shell"), paths=..., cwd=...,
process_environment=...)`. Omitting `builtin_names` preserves the complete
standalone bundle. A selection without device sidecars performs no sidecar
discovery; explicit process environments also apply to shell calls, exactly as
given. Without one, the host uses its own environment and, on macOS, puts the
user's login-shell `PATH` first (see `openagent_shell.shell_core.user_environment`),
because a GUI-launched app only inherits the launchd `PATH`. This is a
host configuration API, not a routing argument accepted from a model or client.
The selected-bundle tests verify these boundaries using a real shell process.

The broker probes the computer-control catalog in a disposable process.
After consent, it starts a native helper on the first request from each exact
local principal. Window observations, text changes and element references are
kept in that process. Disconnecting the principal closes it, and withdrawing
consent closes all helpers. After reconnecting, observe the window again
before using an element number. This separation does not restrict OS access to
a particular window. The host still checks consent and serializes mutations
across principals. Browser profiles keep their separate network/account scope.

The usage reference below documents the preserved product behavior.

The `1.0.0b4` source candidate composes device-tools `1.0.0b3`. Its local
computer-control source lists desktop windows, captures one by the returned
window/process pair, and discovers displays for explicit screenshot and pointer
targeting. The desktop app's checked-in
resource manifest still points to the previously signed bundle; a new signed
multi-platform bundle and installer lock are required before installed app
users receive these tools.

The `1.0.0b5` Python adapter composes device-tools `1.0.0b4` for standalone
server hosts. It supports the server-owned browser's externally supervised
shutdown contract. App and CLI installations continue using their existing
signed native bundle until a separately qualified bundle update is published.

# OpenAgent Host Tools

`openagent-host-tools` is the local capability host shared by OpenAgent's
Desktop and interactive CLI clients. It exposes filesystem, editor, shell and
configured local MCP servers from the computer on which the client is running.

The package can be imported as a Python API or launched as an NDJSON stdio
sidecar:

```console
openagent-host-tools
```

The protocol version is `openagent-host-tools/1`. Requests are one JSON object
per line and use the following `type` values: `initialize`, `catalog`, `call`,
`cancel`, `status`, `set_consent`, and `shutdown`.

### Shared broker and upgrades

Every Desktop and CLI process on a user account connects through the stdio
shim to one per-user broker (a Unix socket or a Windows named pipe). `shutdown`
only closes the caller's connection. `initialize` reports the broker's
`host_tools_version`, `broker_pid` and `features.retire`.

Before connecting, a client probes the running broker. If it is older than the
client's own bundle, the client sends `retire`, and that broker stops after
replying. If it predates the version handshake, the client checks that the
`broker.pid` owner is a host-tools `--broker` process, then sends SIGTERM and,
after a bounded wait, SIGKILL. The client then starts its own broker. A newer
or unparsable version is left running, so the broker only moves forward and
two installations do not keep replacing each other. When a broker retires,
calls still in flight on other connections end with the usual
disconnected/indeterminate result.

Broker teardown is bounded: open connections are aborted, the endpoint close
waits at most 5 s, and a broker that has not finished 20 s after SIGTERM/SIGINT
exits anyway. Up to `1.0.0b16`, a broker with any connected client hung on
SIGTERM, because Python 3.12's `Server.wait_closed` waits for every connection.
That is why an upgraded app could keep being served by the previous version's
tool code until the broker was killed.

Local access is fail-closed. A user enables it once per device with the Desktop
client or:

```console
openagent-cli local-tools enable
```

The broker reuses the device consent for subsequent calls with the OS user's
permissions. On macOS, if the tool host receives a permission denial for
`read_text_file`, `attach_file` or `list_directory`, Desktop first tries its
own OS access. If necessary, the user can select the exact file or directory
for that one operation. Only built-ins and MCP plugins explicitly present in
`client-mcps.toml` are loaded.

Desktop and CLI share `~/.openagent/user/client-mcps.toml` and
`~/.openagent/user/client-tools-consent.json`. Set
`OPENAGENT_HOST_TOOLS_HOME` to override that user directory. Internal lease,
idempotency and audit databases live in its `host-tools/` child directory.

The release bundles obtain computer-control and Agent-in-Chrome sources from
the installed `openagent-device-tools` package, maintained in `openagent-tools`. Each native bundle contains a
`bundle-manifest.json` with the version, size and SHA-256 of every runtime file;
frozen hosts verify it before starting a sidecar. Tag `v0.1.0` publishes the
universal Python wheel and native macOS, Linux and Windows x64/arm64 archives
with detached checksums.

The Python built-ins also have official MCP stdio entrypoints:
`openagent-filesystem-mcp`, `openagent-editor-mcp`, and `openagent-shell-mcp`.
The shell advertises the experimental capability
`openagent/shell-completion` version `1`. Background completion is delivered as
a standard `notifications/message` logging notification from logger
`openagent.shell`; its `data` object is the same `shell_completed` event emitted
by the embedded capability host. MCP consumers should register a logging
callback and route that logger's data into the agent event/autoloop path rather
than treating it as diagnostic text.

### Python task guest

[Host Tools 1.0.3](https://github.com/openagent-uno/openagent/releases/tag/host-tools-python-v1.0.3)
uses Device Tools 1.0.1 with Computer Control 0.2.1 and Agent in Chrome 3.2.0.
Keep browser and native references on the device that issued them. On macOS,
the helper enables accessibility before matching the selected window. If two
windows still match, observe again before acting. Ask before taking focus.

[Host Tools 1.0.2](https://github.com/openagent-uno/openagent/releases/tag/host-tools-python-v1.0.2)
uses Device Tools 1.0.0. The Python guest and the signed desktop bundles
have independent release artifacts. Match the guest to its pinned wheels and
verify the native release index before enabling a device.

The [1.0.1 guest](https://github.com/openagent-uno/openagent/releases/tag/host-tools-python-v1.0.1)
uses [Shell 1.0.0](https://github.com/openagent-uno/openagent-tools/releases/tag/v1.0.0).
The host reports a running background command as kept work after the call
returns. This protects the machine from idle suspension until the command
exits. The installed guest test exercises both transitions with a real process.

Like the 1.0.0 guest, this release
uses the capability host published with [Core 1.2.0](https://github.com/openagent-uno/openagent-core/releases/tag/v1.2.0).
It includes the placement transport and enforces the read-only ceiling and
controller generation on shared computers. Upgrade the guest with its complete
requirements file. Mixing an older host into this set can leave a node waiting
for a transport it cannot start. Existing native installations keep their
signed bundle and consent store until their own update.

The Python guest release ships the Host Tools wheel and a single hash-locked
requirements file for the host and its dependencies. Download the requirements
from the selected immutable release, then install in the guest's virtual
environment.

```console
python -m pip install --require-hashes -r guest-requirements.txt
```

In a dedicated Linux task guest, set `OPENAGENT_TASK_SURFACE_WORKSPACE` to
the absolute path of the existing workspace before starting the host.
After local consent the shell advertises `task_surface_open`,
`task_surface_attach`, `task_surface_read` and `task_surface_input`.
To enable a preview, also set `OPENAGENT_TASK_PREVIEW` to a configured
loopback port and path such as `18285:/`. The catalog then includes
`task_surface_preview`. The host receives the enrolled user's task scope
from its control transport. Each guest should be dedicated to its assigned
task, with the shell running as the unprivileged workspace owner.

The Python tag is `host-tools-python-v1.0.0b20`. This composition pins Device Tools `1.0.0b20` and Shell `1.0.0b5`. Native archives and Desktop
and CLI bundle indices use their existing release channels.

Host Tools `1.0.0b21` pins Filesystem `1.0.0b4` and Device Tools `1.0.0b21`.
The bundle advertises local file and managed browser download attachments and
can report a macOS file permission denial to the currently authorized client.

### Browser observations

In 1.0.2 the browser returns text changes after an action. Use the tab
identifier and element references from the same document. For native macOS
controls, call `computer_observe` on the intended window and process, then
`computer_act` with its local element numbers. An ambiguous window requires
a fresh observation. Do not retry an uncertain input or take foreground
control automatically.

Host Tools `1.0.0b22` includes Device Tools `1.0.0b26` and the
`agent-in-chrome` 3.1.0 catalog. When the connected target offers
`observe: "compact"`, a `navigate`, `computer` or `form_input` call can
return the resulting page controls and references in the same response.
Omitting the option keeps the previous behavior. For a separate observation,
use `read_page` with `filter: "compact"` on the same tab.

Check whether the requested change took effect before repeating an action.
If the page changes, read the current document to obtain fresh references.
The host still applies the existing device consent and target permissions.
Clients receive the new schema when they connect to the updated host and
refresh their catalog.

### macOS permission checks

The clean CI runner reads the pointer position without requesting control.
A read-only accessibility snapshot and a recording probe must each return
their own permission code. Run the grant-resetting archive check only on a
disposable runner. On a working desktop, test with owned windows and the
existing permissions.
