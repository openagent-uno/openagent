# Private workspace and paired memory evaluation

Local development qualification for the [private workspace](../site/guide/memory.md)
based on standalone `e0ce33ec` and Core `edd6d926`. The two local wheels
carry the development suffix `+cycle3`. The stable package pins still
select the earlier runtime. On that runtime the new screen is hidden.
No publication, rollout or change to a live account is part of this test.

## Integration coverage

| Layer | Result |
| --- | --- |
| Product Python suite during development | 1,061 passed, 1 skipped and 112 passing subtests |
| Final installed wheels | 135 passed across private methods, preferences, typed procedures, history reminders and signed gateway tests |
| Desktop and common unit tests | 170 and 379 passed |
| TypeScript and lint | Typecheck passed, 30 lint warnings, zero lint errors |
| MCP application tests | 69 passed and two optional integrations skipped |
| Playwright Electron | Two private learning and workspace scenarios passed twice with one worker |

The desktop tests exercise the exported web UI inside Electron with a
deterministic gateway. They check pause, schedule consent, approval, a daily
reminder, two stages with changing revisions, result acceptance, preview
and confirmation before restoration. The selected file uses a simulated
file handle. Native picker permissions and external file races require
separate testing. The model tests use a temporary signed HTTP gateway with synthetic
accounts. One additional test per model connects Electron's workspace
requests to that gateway. Device transport and unrelated screens use
fixtures. Both models completed the plan in Electron, showed 10 and
recorded an accepted plan with six actual model calls on the server.

## Local inference

Python 3.11.9, MLX 0.33.0 and mlx-lm 0.32.2. Both MLX Community models
use 4-bit weights. Supply local model directories at these revisions.

| Model | Revision |
| --- | --- |
| Qwen3-1.7B-4bit | `3b1b1768f8f8cf8351c712464f906e86c2b8269e` |
| Qwen3-4B-Instruct-2507-4bit | `50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b` |

With the candidate Core and server installed together, run the commands
for each model from the repository root.

```sh
python scripts/qualify_personal_learning.py "$MODEL" --product-prompts
python scripts/qualify_workroom.py "$MODEL"
# Optional. Build Electron in test mode and export the adjacent web app first.
python scripts/qualify_workroom.py "$MODEL" --desktop "$DESKTOP_TEST_DIR"
```

The workspace test creates a draft via chat, approves it, extracts another
method from an example, then checks two parallel observations and a final
calculation under a call cap. The roles have different inference contexts
with the same underlying model. The two counts were 6 and 4. Both models
recalled the approved method in a new chat and returned 10. The plan
reserved six calls. The user must accept the result. The test also checks
that pausing suppresses the recalled method.

In a second scenario both models processed two ordinary demonstrations
in separate Italian chats. The runtime proposed one method with two
observations. After approval, both models answered 7 when asked to apply
the method in a fresh chat. Both runs verified that the original remained
in effect pending approval of a correction, that undo restored it and that
three negative ratings suppressed further recall.

Each 21-turn regression run passed its assertions with 16 inferences and
five direct replies. On turn 20 the larger model unnecessarily requested
tools for supplied data with personal learning paused. This test checks
the absence of private instructions on that turn.

The initial small model omitted the final reporting action from a draft.
An adaptive format example and an explicit length check now guard against
this truncation. Both final drafts included documenting the discrepancy.
The check cannot prove semantic equivalence. In the separate personal
learning run the small model shifted the subject from launch to meeting
while preserving Friday. The date check catches invented dates and digits
on short summaries and does not guarantee factual accuracy.

## Paired memory benchmark

Use a trusted local checkout of Hermes Agent at
`d8778557d325ba4ad5c7da02ec9717c7e7b72e66`. The runner checks the hash
of the memory store module. Run in an isolated test environment with the
reference dependencies and no personal data. Output files must be new.

```sh
python scripts/benchmark_private_recall.py "$MODEL" "$HERMES" "$OUT/numbers.jsonl"
python scripts/benchmark_private_recall.py "$MODEL" "$HERMES" "$OUT/workflows.jsonl" --suite workflows
python scripts/score_private_recall.py "$OUT/numbers.jsonl" "$OUT/workflows.jsonl"
```

Each of the 200 synthetic cases is paired across systems for each model.
There are ten task families with repeated variations, including corrections,
missing fields, dependencies and arithmetic. Each side receives a fresh
private store, the same method and request, no tools, temperature zero,
thinking disabled and an output limit of 16 tokens. Order alternates.
OpenAgent renders the selected approved method. Hermes renders the
corresponding user memory. This isolates prompt delivery after selection.
It excludes autonomous discovery, tool execution, the full agent prompts,
multiple competing memories, approval quality and product UX. These cases
were used during development and are unsuitable as an independent ranking.

| Model | Suite | Exact OpenAgent | Exact Hermes |
| --- | --- | ---: | ---: |
| 1.7B | Numbers | 37/100 | 49/100 |
| 1.7B | Workflows | 44/100 | 50/100 |
| 4B | Numbers | 84/100 | 97/100 |
| 4B | Workflows | 78/100 | 80/100 |
| Both | All | 243/400 | 276/400 |

Exact scoring trims surrounding whitespace. Applying the same secondary
normalization to both systems gives 272 and 304 respectively. It allows
a verified scalar equation, case changes and a trailing period. Combined
prompt and completion tokens were 27,434 and 50,994. These measurements
do not establish a general cost, speed or quality advantage. Both models
struggled with missing information. The larger one returned the expected
missing-field marker in 2 of 20 OpenAgent cases and 0 of 20 Hermes cases.
