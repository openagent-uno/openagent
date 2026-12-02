# Models

OpenAgent is model agnostic by design. It supports API-based providers (OpenAI, Anthropic API, Google, Groq, xAI, DeepSeek, Mistral, Cerebras, Z.ai, OpenRouter, Moonshot/Kimi, Qwen) and self-hosted OpenAI-compatible servers (Ollama, vLLM, LM Studio, llama.cpp — via the `local` provider) — every model gets the same MCP tools, memory behaviour, channels, and client surfaces.

## One entry model, then a team

Every turn goes through `ModelDispatcher`. It:

1. Reads the enabled models from the `models` SQLite table.
2. Resolves an **entry model** for the session — **without calling an LLM to do it**. The order is: a **per-session pin** (`pinned_sessions` table) → the model flagged `is_classifier` in the catalog → the **first enabled** model in catalog order.
3. Dispatches through `TeamRouterProvider`, which builds one `Team(mode=coordinate)` per session: the entry model leads, and every *other* enabled LLM joins as a member with a `role` blurb drawn from its `tier_hint`. The leader answers directly or fires one or more `delegate_task_to_member` calls, which run **concurrently** within a turn. With only one LLM enabled the team is skipped and the lone leader runs through a bare `NativeProvider`.
4. Runs the chosen model through its `framework` — today every shipped model runs on the `api-based` framework (direct provider API calls via the native runtime), but the dispatch seam stays generic so future frameworks can be wired in alongside it.

Conversation state lives in one canonical sessions store shared across frameworks, so history never splits no matter which member answers a given turn.

::: warning `is_classifier` does not name a classifier
Despite the column name, no cheap classifier model reads your message and picks a route. `is_classifier` is a **stored preference** — the persistent "default team leader" hint you set in the model-manager UI. The per-turn intelligence lives in the team leader's own `delegate_task_to_member` decisions, not in a routing pre-pass.
:::

## Pinning a session to one model

A session is **not** bound to the first model that served it. It stays on a `runtime_id` only when something explicitly pins it:

- **Ask the agent** — "always use claude opus for this chat". It calls `model_manager_pin_session` on its own session id.
- **REST / UI** — the model picker in the desktop app.

Pins live in the `pinned_sessions` table (which replaced the pre-v0.14 `session_bindings` table) and survive restarts. `unpin_session` returns the session to normal entry-model resolution. If a pin points at a model you later disable, the dispatcher heals it automatically — it drops the pin and falls through to the flag / first-enabled order rather than failing the turn.

## Providers and models live in the DB

Provider credentials (`api_key`, `base_url`) live in the `providers` SQLite table. Manage them via:

- **From the agent** — the `model-manager` built-in MCP exposes `list_providers`, `add_provider`, `list_models`, `list_available_models` (dynamic discovery via the provider's `/v1/models` or OpenRouter fallback), `add_model`, `update_model`, `enable_model`, `disable_model`, `remove_model`, `test_model`.
- **REST** — `GET/POST/PUT/DELETE /api/providers` and `/api/models`, plus `/enable` and `/disable`. `GET /api/models/available?provider=openai` returns the live catalog for a given provider.
- **UI** — **Settings → Models & Providers**: a provider grid containing independent named API connections and subscription accounts. Open a card to manage its models, connection and budget. **Connect provider** adds another connection, including another account with the same vendor.

The per-provider **model list** (which ids are available to route to) lives in the `models` table. Each row carries `kind` (`llm` / `image` / `tts` / `stt`) so the router never crosses capabilities.

## What a model can receive

Each language model declares the inputs it accepts natively in
`metadata.input_modalities` (`text`, `image`, `audio`, `video`, `file`), and
`metadata.input_modalities_source` says where that came from: `provider` (the
provider's model catalog), `default` (inferred from the model family) or
`manual` (set by a person). Images, audio and video reach a model only when it
declares them; otherwise the turn uses a compatible model or an attachment
reference.

You rarely set this by hand. Registering a model reads the provider's
declaration, and changing a provider's endpoint, key or accounts (for example
after a sign-in) re-reads it for every model of that provider. To re-read it on
demand, call `POST /api/providers/{id}/refresh-capabilities` or use **Refresh
from provider** in the app. A declaration you set by hand (`input_modalities`
on `PUT /api/models/{id}`) is never overwritten; send
`input_modalities_source: "auto"` to hand it back to the provider.
`GET /api/models/available` shows the inputs each listed model would be
registered with (`detected_input_modalities`).

## Who is serving a provider

`GET /api/accounts` lists the accounts behind each provider that reports them
(a subscription service or OpenAgent's own credential pool). Each account and
each provider carries a `status`: `ok`, `rate_limited`, `auth_expired` (the
sign-in no longer works and must be renewed on the service) or `unreachable`.
Quota appears only when the upstream reports it. The owner can read native
subscription usage. An operator can add specific active network handles to
`OPENAGENT_ACCOUNT_USAGE_READERS` in this agent service's environment, using
commas between handles. The grant applies only to the account usage snapshot
and requires the user's verified device certificate. In **All members** mode,
active members can manage model definitions and change provider labels and
enablement. The primary owner manages connection endpoints, credentials,
sign-in and linked accounts.

The app probes `GET /api/providers/contract` before creating native connection
aliases. Servers without that contract keep the existing provider/model
wizard and edit forms, so clients can be upgraded independently of their
agents during a staged rollout.

## Subscription accounts and API connections

Claude and Codex subscription protocols run inside Core. New subscription
connections need no external proxy URL or process. Each named account has its
own card and toggle, and can coexist with API connections to the same vendor.
The connection's stable alias selects credentials independently of its vendor
and the model id. Legacy external compatible endpoints continue to work until
the host explicitly migrates them offline.

The owner starts sign-in at `POST /api/providers/{id}/sign-in/start`, opens the
returned authorization URL, and completes it at
`POST /api/providers/{id}/sign-in/complete` with `{state, code, name?}`. A code
or complete callback address is accepted. Tokens and PKCE verifiers never
reach the app. `PUT /api/providers/{id}/accounts/{account_id}` changes the
exact account's name or enabled state. Use a separate connection for each account.

If a subscription endpoint sends HTTP 200 and then reports a 401 before its
first output frame, a configured account group can try another enabled account
for the same vendor and model, within its budget. Once the provider emits a
frame, even one without text, a subsequent error ends the stream. The partial
reply is preserved and the request is not replayed. A legacy `subscription_refused`
event without a numeric status counts as 400 and does not by itself switch
accounts.
[Core account failover](https://github.com/openagent-uno/openagent-core/blob/v1.1.0-beta.184/docs/subscriptions.md#declared-account-failover).

## Usage below the chat composer

The chat shows the last reported context-window saturation separately from
provider quota. Open **Context** for the session breakdown and **Usage** for
accounts, provider-reported windows, resets and cooldowns. Usage refreshes
while the chat is focused. A failed refresh keeps the last reported values for
that agent and marks them as stale. An upstream that withholds quota has no
percentage, and a login without access sees an unavailable state.
Closed quota windows and accounts that require sign-in do not show quota meters.

**Use account** selects the same model on a reachable connection that reports
one available account. It uses the existing per-session model pin, so the
choice applies to that conversation. The provider still applies its declared
routing and fallback policy. Multi-account pools display their reported quota
and continue to route internally. **Use automatic routing** clears the pin.

Provider tabs sit above the search field and show the selected provider's
enabled catalog. Search within that provider by model or account. The tabs
carry the product's provider marks. Within a provider, model classes show the
newest versions first using release dates when available for the class and
version numbers otherwise. A model registered on several accounts has one
row and an account selector for that model. **Effort** and **Speed** stay
visible beneath the scrolling model list. When browsing from Auto or on a
different provider tab, the panel previews the first displayed model.
Choosing a preset from the preview pins that model and preset to the chat.
Moving between tabs or searching leaves the current session pin in place.
The controls select options on the same connection and preserve the other
setting when a matching combination exists. A control appears when at
least one value is available for the model. An unspecified setting has no
selected value. When the connected server supports live subscription catalogs,
reopening the picker refreshes the available models and settings for that
account. New models can be selected in a chat as soon as the provider advertises
them. The provider supplies the descriptions, supported effort levels and
service tiers. Global provider settings stay in model administration.

On desktop and web, close **Context**, **Usage**, or the model picker with
its close button, Escape, or a click outside. Dismissing an open **Speed** or
account menu keeps the model picker open.

The chat header includes a host selector when there is more than one saved
agent. Choose the agent that should run a fresh session on its own host. Tools
shared by a connected device use their device consent and do not run the
agent there.

The desktop composer starts taller and grows to fit several more lines.
**Handoff** lets a user pick another saved agent and edit a bounded excerpt of
recent loaded chat text and the current draft. After that agent authenticates,
OpenAgent opens a new unsent draft there. Tool bodies, attachments and
unconfirmed sends are excluded. Review the draft and send it separately.
The host and handoff dialogs have a close button and also dismiss with
Escape or a click outside before connecting.

## Model settings and budgets

After a section save, the App invalidates older in-flight configuration reads
before fetching current settings. A refresh cannot reuse a pre-save response.

Text/multimodal, image, speech (TTS) and transcription (STT) are peer model
categories within each connection. Model forms use Core's `settings_schema`;
credentials stay in connection settings. Blank parameters inherit defaults,
while zero is explicit. Supported inputs and default-model selection remain
available for text models. Discovery and manual model ids share the same path.

Provider headers open a budget shared across that vendor. Connection cards and
models have their own scoped budgets; migrated shared caps remain visible.
Quota is independent of those caps and appears only when upstream reports it.
Usage enrichment loads progressively: a slow quota endpoint cannot hold the
catalog behind a spinner. An unreported quota or unavailable usage source is
shown explicitly. Recorded zero cost is not evidence of a free API model.

Routing caps currently govern reasoning models. Image/audio adapters that do
not record billable usage cannot offer reliable monetary meters or hard spend
caps; their forms explain this coverage instead of claiming enforcement.

## Local / self-hosted models

The `local` provider targets any OpenAI-compatible server you run yourself — Ollama, vLLM, LM Studio, llama.cpp. Because the endpoint is yours, **`base_url` is mandatory**: set it to the server's `/v1` root, e.g. `http://localhost:11434/v1` (Ollama), `http://localhost:8000/v1` (vLLM), or `http://localhost:1234/v1` (LM Studio). If you leave it unset the model build fails fast with a clear error rather than silently falling back to OpenAI's endpoint.

```text
> use model-manager to add a provider named local with base_url http://localhost:11434/v1
> then list_available_models for it and add llama3.1
```

`api_key` is optional — keyless servers get a harmless placeholder so the OpenAI SDK client initialises; if your server enforces a key (e.g. vLLM `--api-key`), set it on the provider and it takes precedence. Model discovery hits your server's `/v1/models`, so `list_available_models` shows whatever you've pulled (`ollama pull …`); you can also `add_model` ids by hand.

## No models enabled = reject

With zero enabled models in the DB, the gateway replies with a clear error (`"No models are enabled. Add one via /models…"`) instead of silently falling through. Use this as a forcing function: no config, no service.

## Cost tracking

Every dispatch gets logged to `usage_log` with input / output tokens and computed cost. Prices come from the user's per-model metadata first, then OpenRouter's live catalog. There is no bundled offline pricing table — if OpenRouter is unreachable at the moment cost is computed, the entry is logged as `missing` with zero cost (a free-tier model likewise resolves to zero). `GET /api/usage` returns the running totals; `GET /api/usage/pricing` returns the price-per-million table used for cost computation.

## Hot reload

Edit a model via the manager MCP, the REST endpoints, or the UI — the gateway sees the bumped `updated_at` on the next message, rebuilds the routing table, and the new model is live. Each `TeamRouterProvider` drops its cached per-session team, so the next turn rebuilds with the new membership. Pinned sessions keep their pin; enabling a second model promotes a single-agent deployment to a team on the very next turn.

### Connection names and linked accounts

Open a provider's **Connection** tab to edit its connection name and choose
**Save name**. The server advertises support for this operation. Subscription
cards and connection details show the linked account's name and identifier
separately from the connection name. Search also matches this account identity.
