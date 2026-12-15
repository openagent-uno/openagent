# Channels

Channels carry text and supported media, including images, files, voice and
video. Standalone Telegram defaults to editable live replies. Slack and
Discord default to quiet delivery. See [Live messages](#live-messages).

Core owns the shared command catalogue and semantics. Each host advertises its
supported scopes; instance administration commands appear only where supported.
`/new`, `/clear` and `/reset` stop current work and queued input, then start a
fresh conversation while keeping long-term memory and the vault. Hosts retaining
history keep the previous conversation readable. Shared conversations cannot be
reset by one member.

The standalone gateway-backed private bridges retain the previous conversation
and persist the current conversation selector. A confirmed reset creates a new
session, carries over an explicit model selection, and commits the selector
before reporting success. Subsequent messages, commands and confirmed outgoing
deliveries use it, including after a gateway reconnect or server restart.
Admission is serialized with reset completion; the lock is released as soon as
the input is submitted, so `/stop` and `/new` can still interrupt a running model.
An unavailable storage write reports failure instead of claiming a reset.
This does not add command support to hosts that do not advertise it.

Hosts embedding their own runtime use the independently versioned
[official channel bridges](./embedded-channels.md), rather than installing the
standalone framework. Conversational channels and provider MCP connectors are
separate capabilities with separate grants.

## Telegram

```yaml
channels:
  telegram:
    token: ${TELEGRAM_BOT_TOKEN}
    allowed_users: ["123456789", "987654321"]
```

Features: inline stop button, voice transcription (faster-whisper local or OpenAI Whisper API), markdown rendering via HTML parse mode.

The bridge registers the host's supported commands with Telegram's `/` picker.
For the session scope these are `/new`, `/clear`, `/stop`, `/status`, `/context`,
`/help`, `/compact` and `/model`; `/reset` and `/queue` are typed commands hidden
from the picker. `/new` requests inline confirmation and reports success only
after the host completes the reset. A host lacking command support reports that
the conversation was not reset.

From channel-bridges beta17, failed menu registration retries during healthy
polling after the provider backoff; a successful unchanged menu is not written
again. `RetryAfter` accepts both SDK duration representations. The menu describes
host capabilities, and its registration does not prove live reset acceptance.

## Discord

Discord, Slack and WhatsApp need their bridge SDK (`openagent-framework[discord]`,
`[slack]`, `[whatsapp]`). The frozen server is built with `[all]` and the source installer requests
them; for a manual wheel installation, install the matching extra. A configured
channel whose SDK is missing logs one startup error and is skipped.

```yaml
channels:
  discord:
    token: ${DISCORD_BOT_TOKEN}
    allowed_users:              # users allowed to DM/use slash commands
      - "123456789012345678"
    # allowed_guilds: []         # [] = any server
    listen_channels:             # all members may talk in these channels
      - "234567890123456789"
    # dm_only: false             # true = DMs only
    context_messages: 20         # prior messages, 0..100; hard 64 KiB budget
```

Discord has separate private and shared access boundaries. `allowed_users`
controls DMs and slash commands; `listen_channels` controls guild messages and
accepts every human member of each listed channel. An allowed DM user does not
bypass `listen_channels` elsewhere in the server. Configure at least one of
the two lists, or the bridge will not start. `allowed_guilds` can further
restrict which servers own the listed channels. Supports native slash commands
and an inline stop button.

## WhatsApp (Green API)

Direct replies require an incoming message from the configured Green API instance. The sender must match the personal chat address in the notification. A group chat and a notification with incomplete participant information retain the existing audience checks. [Green API incoming message fields](https://green-api.com/en/docs/api/receiving/notifications-format/incoming-message/TextMessage/)

When Green API redelivers a plain text notification, the standalone gateway reuses the original run and its saved reply. This works after a restart. A different provider message with identical text starts a new run. Delivery still requires an acknowledgement from Green API.

```yaml
channels:
  whatsapp:
    green_api_id: ${GREEN_API_ID}
    green_api_token: ${GREEN_API_TOKEN}
    allowed_users:
      - "391234567890"
```

No message editing and no inline buttons — users cancel with `/stop` text command.

## WebSocket (Desktop/Web App)

The desktop app and web app connect to the gateway over Iroh QUIC, authenticated by device certificates. No port configuration or shared tokens needed — the invite ticket carries the coordinator's NodeId, and the client dials directly via Iroh.

For development or custom clients, the loopback proxy exposes a local TCP endpoint:

```bash
# The loopback proxy bridges localhost to the agent over Iroh
openagent-cli proxy
```

This exposes `localhost:PORT` that acts as a plain HTTP/WS gateway, with the proxy handling Iroh transport and device cert presentation transparently.

## Webhook (inbound)

Every channel above is **outbound** — the agent dials out to a platform. The
webhook channel is the one **inbound** doorway: an external service (GitHub,
Stripe, Zapier, a CI job, a script — or a peer agent) calls a URL the agent
exposes and triggers work. It is the inbound analogue of the bridges.

```yaml
channels:
  webhook:
    enabled: true
    host: 0.0.0.0        # bind address (default 0.0.0.0)
    port: 8899           # TCP port for the /hooks/* listener
    public_url: https://hooks.example.com   # optional, shown in the UI
```

Unlike the other channels, the webhook is **not** a bridge — it is a dedicated
`aiohttp` listener the Gateway starts on its own port, serving **only**
`/hooks/{slug}`. The full `/api/*` gateway surface is structurally absent from
that port, so exposing it to the internet never leaks the management API. It is
**disabled by default**; no port opens until you set `enabled: true`.

What the webhook triggers is an **Event** — a first-class object with a name, a
webhook `type`, an input schema, a per-event secret, and a bound action (run a
workflow, fire a scheduled task, or start a chat session). Events are managed in
the app's **Events** screen, the CLI's `/events` menu, or by the agent through
the `events-manager` MCP. See [Events](./events.md) for the full model.

```bash
# Each event has its own path + secret:
curl -X POST https://hooks.example.com/hooks/github-push \
  -H 'X-OpenAgent-Event-Secret: whsec_…' \
  -H 'Content-Type: application/json' \
  -d '{"pusher": {"name": "ada"}}'
# → 202 {"delivery_id": "…", "status": "accepted"}
```

The listener binds a local port; expose it to callers with a reverse proxy or a
tunnel (and set `public_url` so the UI shows a complete address). Provider
presets (`github`, `stripe`, `slack`) additionally verify the sender's signature
over the raw body; `generic` / `generic-hmac` cover everything else.

## Running Multiple Channels

```bash
openagent serve                  # all configured channels
openagent serve -ch telegram     # specific channel only
```

## Live messages

On the standalone server, `channels.telegram.live: true` enables progress in
the conversation. The bridge edits one message as the assistant writes or
changes tools. Each delegated agent gets its own message showing its text,
current tool and eventual outcome. Short updates can be combined between edits.
A long final answer can continue in additional messages to fit Telegram’s limit.

A Telegram rate limit pauses edits and typing in the affected chat. If delivery
can resume within the 90-second retry budget, the next edit uses the most recent
text. An unknown outcome on the first send is reported for reconciliation to
avoid posting a second copy.

To receive just the final reply, set the channel option explicitly.

```yaml
channels:
  telegram:
    token: ${TELEGRAM_BOT_TOKEN}
    live: false
```

Or disable it fleet-wide with the `OPENAGENT_CHANNEL_LIVE=0` environment variable (a per-channel `live:` value still wins). Voice-note turns always use the single-reply path so a spoken question gets a spoken answer rather than a wall of intermediate text.

## Media Support

### Files & images from user → agent

Upload the bytes as the multipart `file` field on `POST /api/artifacts`.
Pass the returned `attachment` reference, including its `artifact_id` and
`artifact_link_id`, in the next turn's `attachments` list. A client using the
compatibility endpoint `POST /api/upload` receives the reference fields at the
top level, along with a legacy storage path and optional voice transcription.
The gateway removes its temporary staging file after upload.

### Agent → user attachments

In an ordinary turn, `send_file_to_user` can prepare a new text export or
an authorized server file. For an eligible file already linked to the
conversation, `resend_session_attachment(artifact_id)` prepares the original.
The agent includes the returned marker in its final answer. Core checks the
session and supplies a structured attachment reference. The bridge still
needs the provider to accept the upload through its native media API.
Check the delivery result before attempting a second send.

New exports based on protected documents require a
[private device chat](./chat-files.md#when-the-agent-uses-private-documents).
A channel cannot acquire that permission by forwarding a marker or path.

## Voice Transcription

Voice messages are transcribed automatically. Two backends (tried in order):

1. **faster-whisper** (local, free, no API key) — install with `pip install openagent-framework[voice]`
2. **OpenAI Whisper API** (cloud fallback) — requires `OPENAI_API_KEY` in environment

The agent answers a voice message with text. No spoken audio reply is sent.

## Bot profile synchronization

In the OpenAgent App, the owner can save a name and thumbnail under
**Settings → Agent Identity**. The standalone server normalizes the image to
a square JPEG and queues profile updates for configured bots. The settings
screen reports each provider's outcome. Save again to retry a rejected
update after correcting its settings or waiting for a rate limit to clear.
This changes the presentation of the configured bot; the OpenAgent network
handle and channel bindings stay the same.

- **Discord** uses the installed bot's profile API. Discord server nicknames
  can still take precedence over the bot name.
- **Telegram** uses the installed bot's default name and profile photo. Any
  separately configured localized names keep their precedence.
- **Slack** needs a dedicated app and an app configuration token with
  `app_configurations:read` and `app_configurations:write`; bot and socket
  tokens cannot manage its profile.
  Set `channels.slack.presentation_app_id` to that app's ID and
  `channels.slack.presentation_config_token` to a reference such as
  `${SLACK_PRESENTATION_CONFIG_TOKEN}`. The bot name and icon apply to the
  app's installations. To restore Slack's default icon, remove the uploaded
  icon in Slack app settings.
- Channels that do not expose a managed bot profile leave their provider
  identity unchanged.


## Editable live turns (beta23)

Live text turns use one editable main provider message for narration, tool
progress, compaction and the final answer. Each observed child session has one
separate editable message headed `Delegated to sub-agent`, showing its own
streamed text, current operation, final reply and outcome. The bridge keeps
the latest pending update and paces edits across the turn. Each send or edit
rechecks the audience and host authorization. An explicit provider rate-limit
rejection has at most two bounded retries. An uncertain initial send is never
blindly repeated. Final answers exceeding a provider's size limit use
continuation messages; files retain the normal attachment path. Quiet and
voice delivery keep their existing semantics.

Hosts may advertise `child` in `progress_kinds` and emit `BridgeEvent("child",
json_frame)` with the exact child `session_id`. A `delta` appends text and a
`response` supplies the complete reply. A `status` updates the operation,
and `turn_complete` or `error` records the outcome. Forward admitted child
events only while their parent turn owns the delivery.

The standalone gateway checks session visibility for each outgoing frame.
If access to a child changes, its remaining updates are withheld while the
parent and other visible children continue on the same connection. A client
reconnecting mid-turn receives each visible session's own replay. A child's
terminal update closes only that child's replay.

Telegram, WhatsApp, Slack and Discord implement the edit primitives. Provider
acceptance for this revision is tested separately; live QA is limited to
Telegram. Offline SDK fixtures do not establish live provider acceptance.
The [Telegram acceptance receipt](https://github.com/openagent-uno/openagent/blob/main/docs/qualification/telegram-turns-public-2026-11-12.json)
records the installed product beta33/Core beta81 checks, including outgoing
history, live child progress and a stopped turn followed immediately by a new
message. Other providers have no live acceptance claim in this receipt.


## Outgoing tool messages and conversation history

The standalone Telegram and WhatsApp messaging tools retain the provider's
native receipt and add `openagent_session` after an accepted private message.
The matching configured bot must attest the exact recipient, and the host
resolves its normal conversation and current network-user authorization. The
confirmed text is recorded as an assistant message through Core beta80; the
next reply can refer to it even when the send originated in a scheduled job.
No fake user turn or extra model run is created. If recording fails after
provider acceptance, the result explicitly reports `message_sent: true` and
`recorded: false` with a do-not-resend notice. Shared/group destinations without
a complete authorized mapping are not silently filed in a private session.


Canonical child runs in standalone stream channels are observed through the
public Runtime event service. The host forwards their own tool progress to
the child-tagged emitter while the parent is still running. Observation does
not execute a model, open a mutable stream session, or cancel a worker when
the observer detaches. Child/session/run lineage and read authorization are
checked before forwarding; parent completion drains bounded pending updates.

A channel input submitted immediately after an explicit stop waits for the
old collector's cancelled terminal boundary. It cannot become a follower of
the stopped reply or reuse that reply's provider message.

## Telegram command confirmation (beta24)

Confirming a command replaces its inline buttons with an execution indicator
before waiting for the host. Completion and failure are rendered as plain text,
so session identifiers and host diagnostics cannot invalidate Telegram Markdown
and leave an apparently unchanged confirmation. The host's completed status
remains mandatory for the success message. This presentation change does not
retry the command or grant additional permissions.

Python product beta35 adopts Core beta83's nonblocking session erasure and
cold-start reset. Confirmed commands no longer depend on a populated model
cache. The [qualification receipt](../../qualification/telegram-reset-2026-11-13.json)
separates installed-package tests, the real Telegram command surface and the
user-confirmed reset, independently correlated with successful host execution.
