# Desktop App

OpenAgent ships an Electron desktop app that connects to any OpenAgent instance via the public gateway. It is an independent client application: it does not bundle the Agent Server, and it expects a running OpenAgent runtime to connect to. The app also registers dashboard, filesystem, editor, shell, computer-control and agent-in-chrome capabilities for its authenticated device context. Other channels and durable automation do not inherit them.

Download published builds from the canonical [OpenAgent release](../downloads.md).

## Quick Start

```bash
cd apps/app
./setup.sh              # install dependencies (universal + desktop)
./start.sh macos        # start Electron in dev mode
```

## Screens

- **Login** — connect to local (`localhost:8765`) or remote OpenAgent via host/port/token
- **Chat** — ChatGPT-style interface with multi-session support, real-time status updates.
  Long transcripts scroll infinitely in both directions: the view renders a bounded
  window (at most 160 rows) and pages canonical history by message id as the reader
  nears either edge, keeping the reading position fixed. A rail of dots on the left
  marks every human prompt of the session (primary for your own, text colour for other
  participants); hovering previews the prompt and clicking jumps to it, loading the
  surrounding page when needed. Opening a search result keeps it in view while
  the latest page loads. **Jump to bottom** returns directly to the newest answer.
  Scrolling between those positions loads the intervening pages.
  Auto-scroll detaches only on a real upward gesture
  (wheel, drag, keyboard, scrollbar), never on programmatic layout corrections.
  The chat requests `timeline=interleaved` on message pages. When the saved stream
  matches the published answer, the gateway includes the assistant's prose before
  each tool and the closing text on the answer row. A page opened in the middle of
  a turn can therefore be read on its own. Copying the answer uses the full text.
  A user or tool row can also carry `transcript_after`. Render these rows
  immediately after their anchor, in array order. The anchor owns the page
  cursor. Keep partial narration in place and show the stopped or failed
  outcome at the end. Supplemental cards carry no executable invocation or
  detail request. Only an authorized child link can open a delegation.
  Clients that omit the interleaved option receive the same stored messages.

  Gateways without this projection return the original conversation rows.
- **Recent sidebar** — sessions, workflow, scheduled and event runs that are actively
  working show the same shine sweep as a running tool card.
- **Vault** *(coming soon)* — Obsidian-style graph view + markdown editor
- **Config** *(coming soon)* — visual editor for openagent.yaml, MCP management

## Building

```bash
./build.sh macos        # → app/desktop/release/*.dmg
./build.sh windows      # → app/desktop/release/*.exe
./build.sh linux        # → app/desktop/release/*.AppImage
./build.sh web          # → app/universal/dist/ (static web)
```

## Auto-Update

Stable desktop installations check for updates at launch. When the download
finishes, choose **Restart Now** to install immediately or **Later** to
install when you quit. On a beta installation, select **Help → Check for
Updates** and **Restart Now**. Choosing **Later** on a beta leaves the
installed version unchanged.

The desktop updater reads the
[`app-update-feed`](https://github.com/openagent-uno/openagent/releases/tag/app-update-feed)
and downloads the matching installer from the versioned App release.
If the installation still uses a retired feed, get the current package
from [Downloads](../downloads.md) and replace the app in place. Keep its
profile and agent directories. The desktop feed does not update phone apps.

## Appearance and window settings

The app reopens with the theme you last chose, starting from the empty window.
Panel sizes, voice and other settings kept by the page also survive a restart:
they belong to the page's local address, so the app asks for the same local port
at each start. If another program holds that port, the app takes a free one and
those settings start from their defaults; the theme is kept.

## If the app cannot start

A problem that stops the app before its window opens is shown in a dialog with
an error code, and the app then quits. A settings file that cannot be read does not
stop it: the app sets the damaged file aside next to the original, with
`.damaged` in its name, and starts with default settings.

## Keep sessions running

In **Settings → Controls**, **Keep computer awake during active sessions** is
on by default in the desktop app. It prevents idle system sleep while visible
or background work is running on connected agents. The display may turn off,
and screen locking is unchanged. Disable the option to follow ordinary system
sleep preferences. It does not keep an explicitly quit app running.

On macOS 13 or later, **Continue with lid closed** is a separate opt-in. macOS
must approve the bundled OpenAgent power service in System Settings → General →
Login Items & Extensions. The app requests registration only when you enable
this setting. Until approved, ordinary idle-sleep protection still works but
closed-lid operation is unavailable. Revoke the service in macOS settings when
needed; switching the option off releases its power override immediately.

The closed-lid service temporarily disables system sleep while work is active.
It restores the preceding setting when work ends, on disconnect or app exit,
and after a lost client lease (at most 47 seconds). It also releases its own
override at critical thermal pressure or 5% battery while unplugged. An existing
global sleep override remains unchanged: OpenAgent cannot restore ordinary sleep
if it was already disabled by another application or administrator. Avoid changing
the same global sleep flag from another utility while OpenAgent owns an override.

Activity belongs to the desktop main process, so changing agent, opening another
window or navigating away from Chat does not stop protection. Active accounts
retain their transport until work ends; explicit logout releases the background
hold without disconnecting sibling windows. A failed observation preserves the
last known running state until activity can be verified again or you disconnect.

Current servers expose the stateless, authenticated `GET /api/history/active`
boolean probe. It checks canonical run state against the viewer's current session
permissions and creates no history pagination snapshots. Older servers fall back
to a bounded recent-session list and local renderer activity; remote work outside
that legacy list cannot be discovered reliably. Upgrade the server for complete
background activity detection.

The feature's [qualification receipt](../../qualification/desktop-power-2026-11-12.json)
distinguishes source tests from signed-service and physical closed-lid validation.
A source change does not update an already installed app.

## Architecture

The standalone monorepo keeps the App sources together:

```
apps/app/
├── universal/          # Shared React Native + Web codebase
│   ├── app/            #   Expo Router screens (Login, Chat, ...)
│   ├── stores/         #   Zustand state (connection, chat, vault)
│   └── services/       #   WebSocket client, REST API, storage
├── desktop/            # Electron wrapper
│   └── src/            #   main.ts + auto-updater, preload.ts, services/
└── common/             # Shared TypeScript types (WS protocol, API)
```

## Shell Scripts

| Script | Purpose |
|--------|---------|
| `./setup.sh` | Install deps (universal + desktop) |
| `./start.sh web\|macos\|windows\|linux\|ios\|android` | Dev server |
| `./build.sh web\|macos\|windows\|linux\|ios\|android` | Production build |
| `./test.sh` | Lint + type check + unit tests |

## Provider connectors and the MCP marketplace

The candidate connector release combines provider integrations and registry
MCP cards in **Connectors → Browse**, using the same responsive card/grid and
the official provider logos. It adds no dedicated Official tab,
badge or separator. Setup and local enable/reconnect/disconnect controls open
from the card; custom MCP registration remains available.

Read [the usage guide](./connectors.md), [configuration/recovery](./connector-operations.md)
and [release status](./connector-status.md) before assuming this candidate UI is
present in a currently installed public build. OAuth availability is decided by
the authenticated receiving server and provider configuration.

## Interactive replies

Chat can display lists, comparison tables, image galleries, carousels, charts,
places, numeric forms and bounded mini-apps in the same reply as text and files.
Select a marker or card to inspect a location. Map data comes from OpenFreeMap
when visible. The list remains usable when the map is unavailable. Selecting
a suggested follow-up adds it to the current draft for review. Reopening a
conversation does not send that draft or run an action. A dated result keeps
its original data. Use Refresh when offered to request an updated result
in the same chat. Sort comparison rows by value without sending another turn.

To get an original upload or a new export, ask in the same conversation.
If the agent used private documents, including through automatic recall,
request the file in a private device chat. See [Files in chat](./chat-files.md)
for examples, limits and help with downloads after reconnecting.

An executable dashboard shows the latest receipt for each of your actions on
that revision. If another device changes the data or completes the same action
while a confirmation is open, the app reloads the view and asks you to review
it. A retry after a connection failure keeps the original request key. If an
operation has an uncertain outcome, check the destination first. Selecting
**Run again** can repeat the effect. Reopening a view never resubmits it.

The app advertises response UI on stream open. For shared chat the server
first accepts the existing dashboard registration. An updated app upgrades
only after the server offers the new format. Disconnection clears that grant.
Older readers can use the fallback text. Stored dashboard assets are downloaded
from their own revision. Markdown export retains captions and filenames and
omits internal links, programs and credentials.

The server pins public runtime wheel digests in `apps/server/pyproject.toml`.
Run `uv sync --locked` in `apps/server` to verify the selected packages.
The universal app uses the package pinned in its npm lock and requires a native
rebuild for the share sheet and WebView dependencies. Roll back the renderer
preference before the server and preserve the history database.
