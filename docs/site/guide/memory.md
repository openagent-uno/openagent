# Memory & Vault

OpenAgent's optional Vault module provides long-term memory as a plain
**Obsidian-compatible markdown vault** — one `.md` file per note, with YAML
frontmatter, `[[wikilinks]]`, and tags. Open the same folder in Obsidian and
graph view, backlinks, and plugins all work untouched.

Vault is independent from Sessions. Sessions searches authoritative
transcripts; Vault searches consolidated notes. Removing Vault registers no
memory tools, hooks, reminder or prompt rules, while the kernel and Sessions
continue to work. The standalone full profile enables Vault and preserves the established recall,
save, quality and Dream rules. Embedding hosts can opt into the same module.

The markdown is the source of truth. On top of it sits a code-enforced
**quality system**: an incremental SQLite + FTS5 index, a quality gate that
grades every note, a mechanical doctor, derived artifacts (`llms.txt`,
`_showcase/`), link-rewriting move/rename, and a git-backed history. The index
is a cache — delete it and it rebuilds from the markdown.

::: tip
For the gate rules, the index, the doctor, git provenance, the `vault-gate` MCP tools, and the `openagent vault` CLI, see **[Vault Quality System](./vault-quality.md)**.
:::

## Personal learning

In a private chat, try “For reports, first collect data, then verify the
sources and prepare a table.” A recognized standing instruction saves an
ordered method. The assistant shows what it saved. Ask for the actual report
in a new message. A request such as “This time, write it in prose” applies
only to that turn.

Open **Memory → Personal learning** to review defaults and compare saved
steps with proposed changes. You can pause learning, reject a draft, pin a
method, undo an edit or forget a method. A pin protects against automatic
suspension. It grants no permissions. **Forget all procedures** also clears
drafts that have become invisible because a source note changed. Notes,
personal defaults, chats and previously created schedules stay in place.

* A directly taught procedure takes effect immediately. Inferred methods
  remain drafts unless supported by the required independent evidence.
  An answer that sounds confident provides no verification.
* Ask “Learn from this conversation” or propose a method from a Vault
  note. Approve a proposal before use. If the note changes or access
  expires, the old method cannot be reused.
* Export an active, source-independent method to move it manually. The
  profile contains typed task and step identifiers. After import, review the
  preview and approve it on the receiving account.
* A registered verifier can report success or a method error. Two verified
  uses in different conversations can yield a scheduling suggestion.
  Review the [schedule](./scheduler.md) before enabling it.

Learning requires a verified identity and a private direct conversation.
The server keeps each person's defaults separate. Recognized task variants
can have different steps. Embedded hosts may also supply a trusted project
scope. Set `personal_learning: false` in the agent configuration to disable
this path. Installations using the separate owner learner or a sealed
connector profile keep their existing storage policy.

## Configuration

```yaml
memory:
  db_path: "~/.openagent/openagent.db"   # SQLite — operational state (see Architecture §9)
  vault_path: "~/.openagent/memories"    # Obsidian markdown vault (git-backed)

  # Semantic recall (optional) — see the section below. Unset = OFF (FTS only).
  embedding_model: "local:nomic-embed-text"          # <provider>:<model>
  embedding_base_url: "http://100.112.201.76:11434/v1"  # any OpenAI-compatible /embeddings
  # embedding_api_key: "${OPENAI_API_KEY}"           # only for a hosted API
  auto_recall:
    enabled: true
    min_score: 0.6      # cosine floor; a weak match is no match (default 0.75)
    warm_budget: 16     # notes the on-turn hook may top up (default 24)
```

Quality-system options live under `memory.vault.*` and `memory.vault_reminder.*` — see [Vault Quality System → Configuration](./vault-quality.md#configuration).

## Semantic Recall

The FTS index above matches **words**. Semantic recall adds a second, complementary layer that matches **meaning** — "the customer paid twice by mistake" finds a note titled "double charges are refunded within 5 days" even with zero shared keywords. For a support agent asked "has this person complained before?" a hundred different ways, keyword-only recall answers "no record" while the note exists — a confident miss, i.e. a hallucination. This layer closes that gap.

**Keep both.** FTS and semantic are not redundant and do not interfere — they are two rebuildable caches over the *same* vault, queried independently, reconciled by the *same* `(mtime, byte_size)` gate so neither drifts from the markdown. FTS wins on exact literals (ticket IDs, version numbers, error codes — which embeddings blur) and is always on at `$0` with no provider; semantic wins on paraphrase. When no embedder is configured the semantic layer is **inert** and retrieval falls back to FTS, byte-identical to before (vision §17).

### How it works

- `semantic_index.py` is a **rebuildable embedding cache** over the vault notes + session digests — a peer of the FTS caches, keyed to the source DB (`semantic_index_<hash>.db`). Delete it and the next sync rebuilds it; the markdown stays the sole source of truth (§5).
- A **background builder** (`semantic_index_builder.py`) embeds the whole vault **off the turn path**, then re-syncs every 5 min (`OPENAGENT_SEMANTIC_RESYNC_SECONDS`) to pick up changed/added/deleted notes. It is a no-op when no embedder is configured.
- The **auto-recall hook** runs one query embed per turn (time-boxed, default 4 s) and injects the top matches before the model answers. A miss or timeout silently degrades to FTS — it never blocks or fails the turn.
- **Alignment on update:** a note whose `(mtime, byte_size)` changed is re-embedded; a deleted note's vector is dropped (a purged note stops being findable); an added note is embedded on the next sync — so the cache tracks the vault, never a second copy of it.

With the SQL document vault, automatic recall can use the authorized local
text index without an embedding service. Set `memory.auto_recall.enabled` to
`true` to allow bounded note references before a turn. An explicit `false`
keeps it off. The standalone server leaves an absent setting to the runtime's
environment and default.

### Backend: local ollama or a hosted API

The embedder is any OpenAI-compatible `POST {base_url}/embeddings`, selected purely by config (`resolve_embedder`), so the **same three keys switch between a self-hosted model and a cloud API** with zero code change:

```yaml
# (a) Self-hosted ollama on a real machine — $0, private. A Mac (Apple Silicon,
#     Metal GPU) reached over Tailscale is ideal; nomic-embed-text is 768-dim.
memory:
  embedding_model: "local:nomic-embed-text"
  embedding_base_url: "http://<tailscale-ip>:11434/v1"

# (b) Hosted API — reliable, ~$0.02 one-time for a 2000-note vault.
memory:
  embedding_model: "openai:text-embedding-3-small"
  embedding_base_url: "https://api.openai.com/v1"   # the built-in default for the openai provider
  embedding_api_key: "${OPENAI_API_KEY}"
```

Resolution order for `base_url`/`api_key`: explicit `embedding_base_url`/`embedding_api_key` → the matching provider row in your config → a built-in default (`openai` → `https://api.openai.com/v1`). If none resolves, the layer stays inert and logs `semantic.embedder_unresolved` rather than raising on the turn path.

::: warning Do NOT run the embedder as a CPU sidecar on a busy cluster
Embedding is CPU-heavy. On a CPU-saturated Kubernetes node (limits oversubscribed far past the physical cores), a single `nomic-embed-text` embed can take **~31 s** — over the 30 s client timeout — so **every** embed fails and the index never builds (0 vectors, silent fall-back to FTS). Raising the pod's CPU limit can't conjure CPU the node doesn't have. Run the embedder off the busy node: a Mac/box over Tailscale, a GPU pod, or a hosted API. On Apple Silicon the same embed is ~140 ms.
:::

### Config → env, and the deploy gotchas

`_build_agent` maps the yaml onto the environment `resolve_embedder`/`auto_recall` read at runtime:

| yaml (`memory.*`) | env var | default |
|---|---|---|
| `embedding_model` | `OPENAGENT_EMBEDDING_MODEL` | unset → inert |
| `embedding_base_url` | `OPENAGENT_EMBEDDING_BASE_URL` | provider row → `openai` default |
| `embedding_api_key` | `OPENAGENT_EMBEDDING_API_KEY` | `local` (dummy) |
| `auto_recall.enabled` | `OPENAGENT_AUTO_RECALL_ENABLED` | `0` (off) |
| `auto_recall.min_score` | `OPENAGENT_AUTO_RECALL_MIN_SCORE` | `0.75` |
| `auto_recall.top_k` | `OPENAGENT_AUTO_RECALL_TOP_K` | `3` |
| `auto_recall.warm_budget` | `OPENAGENT_AUTO_RECALL_WARM_BUDGET` | `24` |
| `auto_recall.timeout` | `OPENAGENT_AUTO_RECALL_TIMEOUT` | `4.0` s |

::: warning Two deploy gotchas
- A container deployment may **also** set `OPENAGENT_EMBEDDING_*` in supervisord's `[program:openagent] environment=`. That is the exec-time value; if you change it you must `supervisorctl reread && supervisorctl update` — a plain `restart` does **not** reload `environment=`. Keep the yaml and the supervisord line in agreement.
- After a restart, stale orphan `openagent … serve` processes can linger with the old env. A fresh pod (or a clean process cycle) is the reliable way to guarantee the new endpoint everywhere.
:::

See the [deployment kit](./deployment.md#semantic-recall-embedding-kit) for a copy-paste setup (Mac Mini ollama LaunchDaemon + per-agent config).

## How It Works

- The agent writes notes as `.md` files inside `vault_path/`
- The `vault` MCP exposes `list_directory`, `read_note`, `write_note`, `patch_note`, `search_notes`, `manage_tags`, etc.; the `vault-gate` MCP adds `vault_gate`, `vault_doctor`, `vault_rename_note`, `vault_backlinks`, and friends
- The system auto-commits every change to git with provenance trailers, and a full-text index keeps search fast as the vault grows
- Open the same folder in Obsidian desktop for graph view, backlinks, and plugin support

## Note Format

```markdown
---
title: Deploy Wardrobe Service
type: reference
tags: [k8s, wardrobe, ovh]
created: 2026-04-07
---

# Deploy Wardrobe Service

rsync + docker build + k3s import...
See also: [[server-architecture]]
```

`[[wikilinks]]`, tags and YAML frontmatter are standard Obsidian conventions.

## System Prompt

OpenAgent injects a framework-level system prompt that covers:

- How to use the vault (`vault` / `vault-gate` tools, wikilinks, tags)
- Prefer MCP tools over shell scripts
- Act autonomously (tool calls are pre-approved)
- Be concise

Your `system_prompt` in `openagent.yaml` should stay short — just identity and a pointer to the vault. Everything else belongs as `.md` notes.

## Private workspace preview

With Server 1.1.17 and Core 1.2.12, open **Memory → Private workspace**. The number beside Memory counts pending items. Your methods, plans, reminders and file copies are private to the current account and agent. Hosts with sealed connectors or owner report learning keep their existing feature set. An older Core leaves this screen hidden.

* **Methods** lets you teach a method, propose an edit, review an example, give feedback, pin a method, undo a change or remove a method and its plans. In a private chat try `Impara metodo chiusura cassa: Conta le scatole; Verifica la tara`. Approve the draft, then use `Usa chiusura cassa` in a new chat. A recurring demonstration can also create a proposal. Review it for private details, omissions and incorrect steps.
* **Teams** takes one goal and your source material. Open a private chat, choose **Teams**, enter the goal and data, set a limit and choose **Start team**. You can also send the example below in a private chat. The coordinator plans, assigns up to three tasks at a time and sends each answer to a separate reviewer. It can reassign a rejected task and continue dependent work automatically. In **Show details** you can inspect the assignments and results, then accept the final answer or delete the board.
* **Plans** takes an approved method and your input. Use a vertical bar between independent tasks on the same line. Work proceeds in stages. Open a private chat before using the configured model. Run one stage or allow the remaining stages while this screen is open. Stop after the current stage to keep the checkpoint. The app shows reserved calls and lets you review results, retry eligible interruptions and accept the final answer. These analysis roles have no tools.
* **Briefing** collects new proposals, repeated errors, file changes, plans needing review and reminders. Try `Ricordami tra 15 minuti di controllare le scorte` and `Il mio briefing`. The app checks while open. Reminders use elapsed time, including fixed 24-hour and 7-day repeats. No background push or external messages are sent.
* **Files** saves up to ten private versions per managed text file. Import text from the device, save a copy and turn on change tracking to receive a briefing item when a new version is saved. Restoring adds another version. You can also download a copy. Where the operating system exposes a compatible file picker, explicitly select a matching file and confirm replacement. A mismatch or revoked access blocks replacement. The app checks the selected file again before committing. Other programs can still race writes outside the browser's control. There is no system-wide watcher.

The host setting `personal_workroom: false` disables the workspace. Pausing personal learning suspends new drafts and method execution. Independent file history and reminder controls stay available.

### Automatic analysis in private chat

Save two private CSV files named `current.csv` and `pending.csv`, each with
columns `units` and `state`. Try `Somma units in current.csv e pending.csv dove state=ready.`
The coordinator reads each source separately, checks each subtotal, combines
the results and replies in chat. You can inspect the sources and review the
answer under **Teams**. Acceptance is a separate choice.

For a supported operation on one table, such as `Sum units in current.csv where state=ready`,
the coordinator can calculate the result without a model call. Supported
operations include sum, count, minimum, maximum and the absolute difference
between two totals. Use complete CSV, TSV or flat JSON tables with one optional
equality filter. Each source can have up to 2,000 rows, 64 columns and 32 KiB.
For an open question about one document the coordinator can use a single
model session. A recognized request with two to four named sources can use a
team. Short English and Italian requests work best. Other requests can still
go to the regular assistant.

You can also compare documents. For example, save
`prima.md` containing `Attivo: B2, F6. Perso: X9.` and `seconda.md` containing
`Attivo: X9, F6. Perso: B2.` Then send this message in private chat.

> Confronta prima.md e seconda.md. Quale codice è attivo in entrambi gli elenchi? Restituisci solo il codice.

The shared active code is `F6`. Replace the first file with
`Attivo: B2, X9. Perso: F6.` and ask again. The earlier analysis becomes
unavailable and the new answer should be `X9`.

For short answers the team checks the original wording and asks a second reader
to solve the question independently. It can check some lists, dated decisions,
explicitly missing fields and options with price or capacity limits directly.

Files can have up to 32 KiB. The team reads a file above 4,000 characters in
pages, which takes more model calls and more time. If you change a file during
the analysis, start again. A question that asks for a number needs a table or
a file of up to 4,000 characters.

Before an open answer appears, the team matches each sentence to exact passages
and checks the conclusion. The board lists those passages, for example
`crew.md:2`. If a check fails twice you see "Analysis incomplete" instead of a
doubtful answer. The checks reduce mistakes and do not remove them. Small models
benefit least. See the measured results for
[open questions](https://github.com/openagent-uno/openagent-core/blob/v1.2.16/docs/qualification/verified-work.md)
and for [short answers](https://github.com/openagent-uno/openagent/blob/main/docs/qualification/document-reasoning.md).

Only use information you want the configured model to see. The coordinator
can read your private copies and any read-only sources explicitly connected
by your host. It cannot pick arbitrary paths or grant itself access. Changes
to a source or loss of permission can invalidate results. Check important
conclusions against the source files, especially decisions based on written
constraints. The [paired trials](https://github.com/openagent-uno/openagent/blob/main/docs/qualification/automatic-teams.md)
show examples of incorrect answers that passed model review.

Select **Turn off automatic analysis** under **Teams**, or send
`Disattiva i team automatici` in private chat. To restore it, select
**Turn on automatic analysis** or send `Attiva i team automatici`.
This setting affects future requests. Pause an active team separately.
The host can disable this feature. Pausing learning also prevents automatic
analysis. Only a private conversation with the owner as sole recipient qualifies.

### Starting a team in chat manually

```text
Avvia un team (13): Scegli la sala adatta. Restituisci solo il nome.
Servono almeno 20 posti e un ascensore. Iris ha 15 posti e un ascensore. Acero ha 25 posti senza ascensore. Cedro ha 22 posti e un ascensore.
```

The optional limit in parentheses defaults to 17 model calls. The supported range is 7 to 49. Each attempt reserves two calls, including review. Model planning reserves one. A simple choice with quantities in the same unit can use a fixed comparison plan and skip the planning call. The limit counts calls, so cost can vary with the amount of text. Rejected and interrupted attempts count against it. The team runs on the server when you leave this page. In the original private chat you can pause work or resume unfinished tasks if the budget allows. After a server interruption, allow up to 150 seconds for recovery to become available. Checked results are kept on resume.

When the coordinator uses two independent analyses and they return different single-word answers, the board highlights both and shows the original input. Review it before confirming the synthesis. Each role uses the configured model in a separate session. Only the coordinator can use the authorized readers and calculator. Only provide information you want that model to process. Recheck important decisions before accepting them. Teams require a compatible Core and gateway with private learning and delegation enabled. See the [local qualification report](https://github.com/openagent-uno/openagent/blob/main/docs/qualification/private-teams.md).
