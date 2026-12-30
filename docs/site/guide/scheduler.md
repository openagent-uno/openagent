# Scheduler and Dream Mode

Scheduler and Vault are independent optional modules in OpenAgent v1.1. The
standalone full profile enables both and registers an integration that schedules
Vault's dream maintenance. A product can enable Scheduler without Vault, Vault
without Scheduler, or neither.

## Scheduler

`openagent-module-scheduler` owns schedule definitions, timezone handling,
firings, deduplication and its worker. Its `agent_tools` surface provides the
`schedule_*` tools; its `host_api` surface lets the product manage schedules
without exposing manager tools to the model.

A schedule can start a normal agent run directly. If Workflows is also active,
it can target a specific workflow version. Workflows is not a dependency of
Scheduler.

```python
ModuleConfig(
    surfaces={"service", "agent_tools", "host_api", "workers"},
)
```

Every firing revalidates its durable delegation and target references. Device
capabilities supplied by an App or CLI turn are not persisted. Timezone, DST,
pending occurrences and event deduplication remain durable across restarts.

If disabling a module would invalidate active schedules, reconfiguration
preflight returns the affected references. The host must cancel the change or
explicitly pause those schedules; nothing is deleted automatically.

## From a private method to a scheduled draft

An eligible method can offer to prepare a draft each Monday at 09:00 UTC.
You can dismiss the offer for this version. Saving copies the steps into a
task visible to task administrators. It starts disabled with no external
delivery. Check the prompt, time zone and source permissions in Tasks
before enabling it. Later edits to your private method leave this copy alone.

A change monitor runs a host check on the schedule. The first observation
and a later change can start work. A repeated observation skips inference.
Only successful work updates the comparison point. Manual runs bypass
the comparison.

## When a scheduled run fails

A scheduled task or workflow that fails with nobody watching is told to the
person it ran for: whoever approved it, or the agent's owner when it was
approved over the owner's own channel. The notice appears over any screen of the
app, also when the app was closed at the time, and stays until that person opens
the run or dismisses it. If the app is open but not in front, the operating
system shows it too. Nothing is sent to messaging channels.

- A failure that will be retried is not final and is not reported.
- A schedule that keeps failing is reported once. It is reported again only
  after it has worked at least once.
- The notice names the task and the public reason. The provider's own error
  stays in the run.
- A run without a recorded person is only logged.

The Core scheduler decides when a failure is final and calls the execution
service's `unattended_run_failed(kind, definition, run)`. Core 1.2.3 and earlier
do not call it, so with those versions no notice is raised.

### Recover one delivery

For a successful scheduled run with registered delivery routes, open the
run and inspect the status of each destination. Check an uncertain send with
the provider before retrying. Only a definite failure can be retried.
Recovery reuses the saved output and its delivery key. It does not repeat
the task or resend to other recipients. Access is checked again.

## Conversation goals and restarts

When creating a goal, select any checks registered by the host. A required
check can wait, pass, fail or ask for help. A model's answer cannot satisfy
it. A receipt for an earlier revision cannot verify current work. Hosts
supply their own data readers, checks and delivery adapters through Core
`EngineExtensions`. The app shows only checks and routes the server provides.


`/goal <objective>` (or the goal bar in the app) keeps the agent working in one
conversation until the goal is achieved, blocked or out of continuations. The
REST surface is `GET/PUT/PATCH/DELETE /api/sessions/{session_id}/goal`.

A restart of the server ends the turn that was working on a goal. About twenty
seconds after it starts (`OPENAGENT_GOAL_RECOVERY_DELAY_S`), the server looks
at every active goal whose last turn the restart interrupted:

- When the agent's owner set, edited or resumed the goal (from the app, the
  API or `/goal`), the server holds a durable delegation for that
  conversation and that exact objective, like the one a loop has. The goal
  starts again in the same conversation, uses one continuation, and the agent
  is told that its earlier turn was interrupted and to check the state before
  repeating anything. Like every deferred run, it cannot use a connected
  device.
- Otherwise the goal pauses and shows why ("The runtime restarted while
  working on this goal…"). Resume it or send a message to continue. This is
  the case for a goal set by another member, and for one whose objective was
  changed outside the app, the API and `/goal`.
- If the restart interrupted a turn that was already such a resume, the goal
  pauses instead of starting a third time, so a step that keeps crashing the
  server cannot loop.

Pausing, finishing or clearing a goal withdraws its delegation.

## Dream Mode

Dream Mode belongs to `openagent-module-vault`. It starts a real child session
that consolidates notes, repairs links, records provenance and writes a durable
receipt. The standalone profile preserves the existing default cadence and reminder
behavior; embedding hosts choose their own module configuration.

```yaml
dream_mode:
  enabled: true
  time: "3:00"
  timezone: "Europe/Rome"
```

Name an IANA timezone when the schedule should follow local wall-clock time and
DST. Without one, cron expressions use UTC.

Removing Vault removes Dream tools, hooks, reminders and prompt instructions.
Disabling Scheduler does not delete Vault data, and Vault can still run a
manually requested maintenance child session.

## Auto-update

Product updates belong to the standalone product rather than the Core Scheduler
contract. During the v1.1 beta transition, installed 0.x clients retain their
historical updater endpoints while new coordinated artifacts are published from
[`openagent`](https://github.com/openagent-uno/openagent/releases). See
[Deployment](./deployment.md#auto-update) for the currently qualified path.
