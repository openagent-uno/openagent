# Ephemeral task runner

`openagent-task-run` executes **one** task with the complete standalone OpenAgent
and exits. Use it when an orchestrator needs agent runs on demand — one job,
container or VM per task, scaled to zero when idle — instead of a long-lived
server. It composes only public commands:

1. `openagent serve --no-warmup` in a new, empty agent directory (full module
   profile: sessions, delegation/sub-agents, scheduler, vault, MCP, and the
   opted-in `server_host_tools`, including `agent-in-chrome` and
   `computer-control`). `--no-warmup` leaves out what a long-lived server
   prepares for later chats: the task arrives at once, so the first-turn
   warm-up would only compete with it, and the voice models would be fetched
   for a process that ends before anyone speaks. A server released before
   the option refuses it; the runner then starts that server without it.
2. `openagent invite --first-user --ticket-only`: the host-created first-user
   invitation, which makes the runner account the agent owner.
3. `openagent-cli connect <ticket> --no-interactive` with a random password.
4. `openagent-cli ask --job-file - --wait-gateway <seconds> --json`: one client
   process applies the optional setup (providers, models, MCP servers or other
   settings through the normal authenticated REST API; `${N.key}` reuses a
   value from response `N`) and then sends one turn over the same connection,
   with the same session and tool behavior as an interactive chat. The client
   starts while the gateway is still starting and keeps dialing it. A setup
   request that fails ends the run before any turn.
5. The server and every child process (MCP servers, browser) are stopped.

```sh
openagent-task-run --config /task/openagent.yaml --message-file /task/message.txt \
  --setup-file /task/setup.json --output result.json --timeout 1800
```

The result is the `ask --json` object (`status`, `text`, `model`,
`attachments`, `session_id`) plus `exit_code` and `duration_seconds`. A setup
that the gateway refused gives `status: setup_failed` with the method, path,
status code and gateway error of each step, never a request body, and no turn
is sent. A setup of the wrong shape stops the run with exit code 10 before the
server starts. When the client could not finish, `error` carries its stable
code, whether repeating is safe and how many requests it had sent. Exit code
11 with `reason: server_exited` or `reason: client_timeout` means the runner
stopped the client: the server process had ended 15 seconds before, or the
client outlived the turn timeout, the startup wait and five minutes for each
setup step.

## Memory in a disposable run

The runner starts in a new, empty agent directory and removes it at the end,
so nothing the agent saves to its vault outlives the task. Turn the memory
checkpoint and the memory review off in the task's configuration:

```yaml
memory:
  vault_reminder:
    enabled: false
```

With it on, the turn carries the marker of a memory review, and the review
would run as a further model round after the answer, when the client already
has its result. The runner stops the server at that point: a review that is
running gets `review_stop_grace_seconds` (five seconds by default) and is
then cancelled, and one that has not started is not started. Leave the setting
on only for a run that mounts a vault it is meant to keep, and read the result
of the review from that vault, not from the task result.

## Input handoff

The runner **consumes** its inputs. Before `openagent serve` starts it reads
`--config`, `--setup-file` and `--message-file` into memory and unlinks them;
the setup batch and the message reach `openagent-cli` together on stdin
(`--job-file -`), never through a file or argv. When the
agent turn begins, nothing the agent runs can find those files. If an input
cannot be removed (for example a read-only Secret volume), the run fails with
exit code 10 before the server starts: no agent turn ever sees a credential
that is still on disk. Inputs must be regular files: removing a symbolic link
(which is how a Secret volume presents its keys) would leave the target behind.
`--keep-inputs` disables the removal; use it only for inputs that hold no
secrets.

Put the inputs in a private, writable, memory-backed directory. On Kubernetes,
a Secret volume cannot be emptied, so copy it with an init container and never
mount it in the runner container:

```yaml
spec:
  automountServiceAccountToken: false
  securityContext: {runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001, runAsNonRoot: true}
  volumes:
    - {name: task-secret, secret: {secretName: <per-run-secret>, defaultMode: 0440}}
    - {name: task, emptyDir: {medium: Memory, sizeLimit: 1Mi}}
    - {name: work, emptyDir: {}}
  initContainers:
    - name: inputs
      image: <registry>/openagent-task-runner:<tag>
      command: ["/bin/sh", "-c", "umask 077 && cp /secret/* /task/"]
      volumeMounts:
        - {name: task-secret, mountPath: /secret, readOnly: true}
        - {name: task, mountPath: /task}
  containers:
    - name: runner
      image: <registry>/openagent-task-runner:<tag>
      args: ["--config", "/task/openagent.yaml", "--setup-file", "/task/setup.json",
             "--message-file", "/task/message.txt", "--output", "/work/result.json"]
      env: [{name: TMPDIR, value: /work}]
      volumeMounts:
        - {name: task, mountPath: /task}
        - {name: work, mountPath: /work}
```

Keep credentials out of the container environment as well: environment
variables of the runner and of every process it starts are readable by the
same account through `/proc`.

### What remains readable during the turn

Consuming the inputs removes the copies the caller handed over. It does not
put a security boundary between the agent's host tools and the server: the
host tools (`shell`, `filesystem`, `editor`, the browser and computer-control
sidecars) run as the same account as `openagent serve`, in the agent
directory. That account can read what the server keeps to do its work: the
agent configuration (including `server_host_tools.browser.proxy`), the agent
database (provider API keys set through setup), the runner's client login, and
the environment of the browser sidecar, which carries the proxy URL. Treat
every credential a run uses as reachable by an agent that has the `shell`,
`filesystem` or `editor` host tool, and choose accordingly:

- disable those tools (`server_host_tools.tools`) for tasks that do not need
  them; Agent in Chrome alone cannot open local files (`file:` URLs are
  refused by `navigate` from device tools 1.0.0b16 and blocked by Chromium for
  pages, and the image adds
  a `URLBlocklist` policy as a backstop);
- give each run scoped, short-lived, spend-limited credentials, revoked when
  the Job ends, and restrict egress to the hosts the task needs.

## Container image

`Dockerfile` resolves the newest published standalone release that supplies a
verified installer. It saves the exact release and installer hash in
`/opt/openagent/install-lock.json`. It also installs Debian Chromium with Xvfb
and the qualified Linux x64 computer-control bundle. Build for `linux/amd64`.
For a historical rebuild, pass both `OPENAGENT_RELEASE` and
`OPENAGENT_INSTALLER_SHA256`. To use authenticated GitHub API requests, pass a
BuildKit secret named `openagent_release_token`. Run as UID 10001 with a writable
`TMPDIR` such as an `emptyDir`.
Both runner images install `chromium-policy.json` in Chromium's managed policy
directory. It blocks local files and external application protocols. A hidden
frame attempting an application handoff can otherwise open a native confirmation
outside the page screencast and intercept input while the stream stays live.
The hosted browser supports web links, WebSockets, embedded documents and
extension pages. A top-level external application link can show Chromium's
blocked navigation page. Use Back to return to the website. Do not approve
native prompts, repeat a click, or send Escape automatically.

## Interactive browser sessions

The image also ships `openagent-browser-session` (device tools ≥ 1.0.0b12): run it
as the container command, instead of `openagent-task-run`, to open the profile's
browser with an authenticated live view so a person can sign in once through the
caller's UI. See the Agent in Chrome README for the live-view protocol.

`Dockerfile.browser-session` builds an interactive-console maintenance release
on a digest-pinned task runner. It installs the published Device Tools console
and its locked Node dependencies into a dedicated environment. The image
inherits its task entry point, standalone product and Chromium binary from the
selected runner digest and installs the current hosted browser policy.

```sh
docker buildx build --platform linux/amd64 --file apps/server/deploy/task-runner/Dockerfile.browser-session \
  --build-arg TASK_RUNNER_IMAGE='<registry>/openagent-task-runner@sha256:<base-digest>' \
  --tag '<registry>/openagent-task-runner:<new-version>' apps/server/deploy/task-runner
```

Run the external navigation check inside a disposable Linux console image.
It uses Xvfb, a temporary profile, a loopback web page and the installed live
WebSocket server. The check fails if a hidden frame steals the next click.

```sh
export NODE_PATH=/opt/openagent/browser-session/lib/python3.12/site-packages/openagent_device_tools/sidecars/agent-in-chrome/host/node_modules
node verify-browser-navigation.cjs
```

Qualify the interactive console with an isolated profile, a fresh viewer
connection after inactivity and a single Enter submission. On a static page
verify that the viewer can request a fresh frame using the advertised
`refresh_frame` capability, without submitting any input. Check the image
provenance and register the published digest with the host. For runners advertising `input_trace`,
verify an opted-in gesture returns only stage, target-change and JavaScript-dialog state.
Device Tools 1.0.0b26 preserves `frame_target`. Preserve the message before its
image and echo the painted view number on input. Check a static page recovers
after missing acknowledgements and a document switch rejects a stale click.
On the agent tool interface, verify `read_page(filter="compact")` and
`computer(action="left_click", ref=..., observe="compact")` against the same
background tab. Expect one click and a text snapshot while the original tab
remains active. An unavailable observation requires a separate read.
Never replay an uncertain input or infer website acceptance from a receipt.
Update the dependency lock from the repository root to isolate the console
from the server project's dependency constraints:

```sh
uv --no-config pip compile apps/server/deploy/task-runner/browser-session.requirements.txt \
  --generate-hashes --only-binary=:all: \
  --python-version 3.12 --python-platform x86_64-manylinux_2_28 \
  --no-header --output-file apps/server/deploy/task-runner/browser-session.lock.txt
```

## Browser state and site access

A disposable agent directory gives each task a fresh browser profile. To keep
a site login between tasks, point `server_host_tools.browser.profile_dir` at
storage owned by the caller and give it one writer at a time; a person signs in
once inside that dedicated profile; set `server_host_tools.browser.exclusive_profile:
true` when the caller guarantees that single writer, so a lock left by a crashed
host does not block the profile. Route page traffic with
`server_host_tools.browser.proxy` (a Chrome `--proxy-server` value, passed to
the sidecar as `OPENAGENT_CHROME_PROXY`) when a task must leave through a
specific network.
Sites may still require interactive verification: the runner never automates
CAPTCHAs or disguises the browser (see the Agent in Chrome README).
