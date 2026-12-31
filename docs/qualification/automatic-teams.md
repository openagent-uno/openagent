# Automatic private analysis and paired coordinator trials

31 December 2026 on macOS with Apple silicon. The engine is
[Core 1.2.12](https://github.com/openagent-uno/openagent-core/commit/9df7bcacb04c7f174deb1e0423930de6aa39acf4).
The comparison uses [Hermes Kanban 1.1.2](https://github.com/NousResearch/hermes-agent/tree/d8778557d325ba4ad5c7da02ec9717c7e7b72e66).
The [workspace guide](../site/guide/memory.md) explains the controls.

## Results

Each coordinator attempted ten questions with each model. Each question
has one predefined answer. A match requires a finished result equal to
the answer after trimming outer whitespace. A blocked or pending result
scores zero. Cases include filtering, differences of totals, decimal sums,
counts, minima, maxima and four decisions across documents.

| Model in MLX | System | Exact | Other answer | Unfinished | Reads | Model calls |
|---|---|---:|---:|---:|---:|---:|
| Qwen3 1.7B 4-bit | OpenAgent | 6 | 2 | 2 | 28 | 84 |
| Qwen3 1.7B 4-bit | Hermes | 5 | 3 | 2 | 28 | 82 |
| Qwen3 4B Instruct 2507 4-bit | OpenAgent | 5 | 3 | 2 | 28 | 78 |
| Qwen3 4B Instruct 2507 4-bit | Hermes | 5 | 3 | 2 | 28 | 78 |

OpenAgent got 10 of 12 numerical results and one of eight document decisions
exactly right. Hermes got nine and one respectively. The difference came from
the smaller model returning 14 for the lowest score across three tables.
OpenAgent checked that value against the source calculation and recovered 9
on retry. Both systems left the four-file count unfinished on the smaller
model and the decimal sum unfinished on the larger one. Both struggled with
multiple constraints, intersecting two lists and distinguishing a proposed
backup from a confirmed one. Both models repeated the same success or failure
on the minimum and venue cases in a separate repeat. Repeats are excluded.

The first development run at Core `99827193` yielded 2/10 and 6/10 for each
system. After inspecting failures, we added calculator assistance on a retry
to both arms and changed the handling of document reviews. The smaller model
improved. The larger one lost the timeline case. These are development
cases reused during tuning. A one-question difference does not establish a
general advantage or predict production quality.

## What was measured

OpenAgent admitted an ordinary private chat request, created native child
runs and recorded the board. The other arm used the unmodified Hermes
SQLite board, dispatcher, reviews, changes, blocks and completions in a
separate process with a fresh home. Its dispatcher's `spawn_fn` used the same
local MLX worker as OpenAgent. The harness supplied both sides with the same
source resolution, task descriptions, dependencies, worker prompts, blind
numeric review and access to a calculator on a failed numeric join. OpenAgent
also checks the final numeric operation independently against its sources.
The Hermes adapter records the board's reviewed answer. An exact computation
is never taken from the answer key.

The tools opened real files containing synthetic records via the runtime
catalog. Each source had to be read exactly once. No production account
or remote service supplied data. Inference used greedy decoding, thinking
disabled, up to 216 generated tokens per call and 17 calls per case.
The first system alternates between cases. Local inference was serialized.
This design measures completion on matched assignments. It does not measure
Hermes chat routing, its default worker process, end-to-end speed or the full
products. A second session using the same model can repeat the first error.

## Reproduction

Use an installed Core with its engine and SQLite dependencies, Python 3.11,
MLX 0.33.0 and mlx-lm 0.32.2. Use a separate interpreter with Hermes
dependencies for the dispatcher (Python 3.14.2 here). Point the arguments
at a trusted checkout and local model directories. Each output must be new.

```sh
python scripts/compare_private_teams.py "$SMALL" "$HERMES_CHECKOUT" "$HERMES_PYTHON" small.jsonl
python scripts/compare_private_teams.py "$LARGE" "$HERMES_CHECKOUT" "$HERMES_PYTHON" large.jsonl
python scripts/score_private_teams.py small.jsonl large.jsonl
```

The workloads in `scripts/private_team_cases.py` had SHA256
`4d34c4c727c0f22ce2a7181d12a4d4a6a1a42fcdf027fbfd5d1f959df88c9585`.
The scorer rejects missing and duplicate pairs, model mixtures within a file,
changed inputs, incorrect read sets or dependency graphs, and inconsistent
verdicts. The JSONL records contain prompts and responses for synthetic data.

## Standalone product check

With each model, a single private CSV returned 6 with zero inference calls.
A private message in Italian referencing two files returned 13 with six
child sessions and six model calls. The desktop displayed both filenames,
the pending review count, reviewers and result. Accepting it persisted the
accepted state. The signed gateway used a temporary identity and test transport
bindings. Only the workspace route in the Electron fixture reached this
gateway. The rest of the desktop used a local test device.

```sh
python scripts/qualify_workroom.py "$SMALL" --case automatic --desktop "$BUILT_DESKTOP"
python scripts/qualify_workroom.py "$LARGE" --case automatic --desktop "$BUILT_DESKTOP"
```

## Release checks

[The immutable Core build](https://github.com/openagent-uno/openagent-core/actions/runs/52940273016)
passed the Linux, macOS and Windows contracts. The installed engine test
report contained 3,509 tests, including 61 skipped, with no errors or
failures. The downloaded release contained 32 assets. All 27 wheel digests
and the SDK archive matched the manifest. The source snapshot and the
package payloads matched the local build. Server and CLI pin the same four
coupled wheels. The server, CLI and host tools lock checks passed.

After integrating the chat reconnect changes, TypeScript, 182 desktop and
395 shared tests passed. ESLint reported 30 warnings and zero errors.
Four desktop management scenarios passed twice before integration and once
again afterwards. In separate collaboration tests, two HTTP assertions
timed out under load, one again on a second run. Both passed in isolation
and the complete 31-test unittest run passed with unchanged deadlines.
