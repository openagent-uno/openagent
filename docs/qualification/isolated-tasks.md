# Isolated task qualification

The [runner documentation](../../apps/server/deploy/task-runner/README.md#isolated-local-transformations)
describes the trust boundary. For reproducible workloads see the
[Core workbench](https://github.com/openagent-uno/openagent-core/tree/v1.2.28/benchmarks/workbench).
The evaluation used a single local 35B service on Windows and fresh Linux
containers inside WSL. Every job had 120 seconds, the same source data
and the same requested output. Model cache could carry across jobs.
Reported wall time includes container launch and exit. It excludes
external grading. No solution or expected result was sent to the adapter.

## Checks

The adapter tests cover filenames, symlinks, pipes, duplicate keys,
oversized and malformed JSON, caller authority, loss of a command receipt,
rejection of incorrect totals and a correction that uses the full file.
The product adapter runs code with guest authority. The model can also
make a mistake that passes a syntax check. Always validate untrusted
output outside the guest before relying on it.

## Memory

A separate three-conversation trial used an ordinary running server.
The first chat stated a synthetic project code. Another request interrupted
the idle review. After the server was idle again, the third chat found the
exact code both times. Default settings used four post-interruption model
requests in 10.6 seconds. With the optional local reasoning switch the
review used five requests in 9.4 seconds. The recall turn itself took 3.5
and 4.3 seconds respectively. The switch is opt-in. One pair of runs
cannot establish a reliable speedup. These times measure recorded model
requests and wall latency, not exclusive GPU execution.

## Thirty single-file jobs

The development pass (seed 471) used the provider's reasoning mode.
Starting a fresh product server solved 28/30 with median wall time
14.95 s. Pi solved 29/30 in 4.89 s and Hermes 29/30 in 18.33 s.
The disposable adapter with a preview solved 30/30 in 6.51 s. Dedicated
transformation mode solved 30/30 in 7.02 s. These are different capability
sets. A disposable process has no chat history, device connection or vault.

For the next passes a common proxy set temperature zero and disabled
reasoning on all three agents. Each agent ran in a separate container.
The engine served one job at a time, rotating order within each shuffled
series. Tests elsewhere on the host could affect wall time. The adapter
received a caller-selected input filename, output filename and a sample
of the input. Pi and Hermes received the same task and files through their
regular CLIs. No domain check was supplied to OpenAgent. An external
grader checked the result after exit, including source integrity. Timeouts
and nonzero exits count as failures even with correct files.

| Seeds 839 and 1447 | Solved | Median seconds | 90th percentile seconds |
| --- | ---: | ---: | ---: |
| OpenAgent first pass | 58/60 | 2.97 | 3.84 |
| OpenAgent after shape guidance | 59/60 | 2.90 | 3.99 |
| Pi | 54/60 | 4.02 | 5.68 |
| Hermes | 54/60 | 13.45 | 17.66 |

The first pass returned records instead of single values twice. After
clarifying output shape we repeated OpenAgent on the same inputs against
the existing controls. The replay failed one currency conversion.
It was faster in 47/54 joint successes against Pi and 54/54 against
Hermes. The two replays are development data. They are not independent
validation. WSL interrupted two batches. Incomplete runs were discarded
and missing trials repeated before counting results.

## New input values

Seed 2903 used the same task families, with fresh values. Here the adapter
included stricter numeric and tool receipt checks. The JSON instructions
were unchanged from the replay. Across the three series we compared
successful pairs separately to avoid rewarding fast wrong answers.

| Seed 2903 | Solved | Median seconds | 90th percentile seconds | Median model requests |
| --- | ---: | ---: | ---: | ---: |
| OpenAgent transformation | 29/30 | 2.78 | 4.06 | 2 |
| Pi | 27/30 | 4.21 | 5.47 | 4 |
| Hermes | 25/30 | 12.76 | 16.71 | 4 |

OpenAgent was faster in 24/26 joint successes against Pi and 24/24
against Hermes. It returned an array instead of a mapping on reconciliation.
Six additional attempts on that input succeeded, three with an explicit
mapping check and three without. None needed repair. They do not change
the score or demonstrate that the check fixed this error.

Combining the two development replays with the fresh run gives 88/90
at 2.897 s for OpenAgent, 81/90 at 4.046 s for Pi and 79/90 at 13.219 s
for Hermes. OpenAgent was faster on 71/80 joint successes with Pi and
78/78 with Hermes. Only 18 of 30 families had correct results from all
three and a faster OpenAgent time on every seed. Pi was faster twice
each on build, tags and windows. This measures a narrow single-file
adapter. It does not establish a general advantage for chat or coding.

## Multiple files

These are five separate synthetic exercises with fixed inputs, used
during development. The caller selected the initial file list for the
adapter. Pi and Hermes received the same files without an initial
preview. No expected values, hidden tests or test commands were passed
to the adapter. A correct artifact with a failed exit counts as a failure.
One Pi log report passed the file checks but the agent timed out. An
earlier OpenAgent run passed all 13 code checks but returned an
unexecuted tool call. We kept that run as a failure and added a
remaining-call reminder for the last three command receipts.

| Job | OpenAgent concise run 1 | Run 2 | Pi | Hermes |
| --- | ---: | ---: | ---: | ---: |
| Orders | 11.55 | 11.56 | 14.67 | 31.01 |
| Bug fix | 30.67 | failed 12/13 | timeout | failed 2/13 |
| Log analysis | 27.60 | 29.08 | timeout | timeout |
| Migration | 4.63 | 4.88 | 9.30 | 16.22 |
| Inbox | 56.34 | failed 69/73 | 11.30 | timeout |

Numbers are seconds on success. A single run per competitor and two
runs of the same OpenAgent variant cannot establish a stable ranking.
The second attempt treated a resolved issue as a new request. For the
code exercise the grader expects successive percentage discounts, as
in the existing implementation. The spec does not explicitly distinguish
that convention from summing percentages. The second answer returned
1434 instead of 1440. We kept the original score and flagged the ambiguity.

Two more trials added general advice on current intent and preserving
unspecified behavior. The inbox passed in 12.12 and 18.19 s. The code
change failed 11 of 13 checks both times and orders failed to exit cleanly
once. We rejected that variant. The retained concise adapter is optional.
For migrations and structured files measure the actual output contract.
For inbox work and code changes use independent domain tests. The model's
claim that the provided tests passed cannot establish correctness.
