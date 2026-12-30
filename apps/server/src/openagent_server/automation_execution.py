"""Native scheduler/events adapter over the same durable Runtime admission."""

from __future__ import annotations
import asyncio
import time
from dataclasses import replace
from uuid import NAMESPACE_URL, uuid4, uuid5
from openagent_core.contracts import RunRequest, canonical_json
from openagent_core.core.logging import elog
from openagent_core.runtime import current_execution_context, current_run_id
from openagent_server.automation_authority import definition_digest


_AUTOMATION_FINALIZE_GRACE_SECONDS = 30.0


def _runtime_deadline_seconds(config, kind, definition):
    """Keep the outer Runtime alive for the definition's full budget.

    Task and event execution policies are enforced inside their respective
    executors.  The Runtime deadline starts slightly earlier and also covers
    final projection writes, so using the same value for both lets the outer
    wrapper cancel an otherwise valid long-running automation first.
    Without an explicit operator deadline or definition budget, the run is
    unbounded just like a foreground agent request; no hidden default applies.
    """
    configured = (config.get("automation") or {}).get("deadline_seconds")
    if configured is not None:
        configured = float(configured)
    if kind == "task":
        from openagent_core.core.execution_policy import task_execution_policy

        policy = task_execution_policy(definition)
    elif kind == "event":
        from openagent_core.core.execution_policy import event_execution_policy

        policy = event_execution_policy(definition)
    else:
        policy = {}
    operation_timeout = policy.get("timeout_seconds")
    if operation_timeout is None:
        return configured
    return max(
        configured or 0.0,
        float(operation_timeout) + _AUTOMATION_FINALIZE_GRACE_SECONDS,
    )


def _definition_enabled(definition) -> bool:
    """True unless *definition* is explicitly switched off (``enabled`` falsy)."""
    value = definition.get("enabled", True) if hasattr(definition, "get") else True
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(value)


class EventTurnDeferred(RuntimeError):
    """An event turn failed for a passing reason before it changed anything."""


class _Operation:
    def __init__(self, operation):
        self.operation = operation

    async def execute(self, request, context, runtime):
        return await self.operation()


class NativeAutomationExecution:
    def __init__(self, service):
        self.service = service
        self.task_hooks = {}
        # The scheduler checks authorization on every tick. Keep the warning
        # useful without flooding logs every few seconds for the same pending
        # historical revision. A successful review/approval clears the key so
        # a later unauthorized edit is visible again.
        self._pending_authorization_logged: set[tuple[str, str]] = set()

    def register_task_hook(self, name, hook):
        if hook is None:
            self.task_hooks.pop(name, None)
        else:
            self.task_hooks[name] = hook

    async def definition_authorized(self, kind, definition):
        key = (kind, str(definition["id"]))
        try:
            current = await self.service.automations.definition(kind, definition["id"])
            await self.service.automations.resolve(
                kind, current, "authorization-check", "authorization-check"
            )
            self._pending_authorization_logged.discard(key)
            return True
        except (LookupError, PermissionError):
            # A disabled definition never fires, so a missing grant is expected
            # (disabling revokes it) and not worth a warning: diagnostics read
            # this event as "an automation is blocked", which a switched-off
            # one is not.
            if not _definition_enabled(definition):
                return False
            if key not in self._pending_authorization_logged:
                self._pending_authorization_logged.add(key)
                elog(
                    "automation.authorization_required",
                    level="warning",
                    kind=kind,
                    definition_id=key[1],
                )
            return False

    async def authorized_definition_ids(self, kind):
        db = self.service.agent.memory_db
        method = {
            "task": db.get_tasks,
            "event": db.list_events,
            "workflow": db.list_workflows,
        }[kind]
        rows = await method()
        authorized = []
        for row in rows:
            if await self.definition_authorized(kind, row):
                authorized.append(row["id"])
        return tuple(authorized)

    async def _execute(
        self, kind, definition, occurrence, operation, payload=None,
        *, projection_run_id=None, scheduled=False,
    ):
        canonical = await self.service.automations.definition(kind, definition["id"])
        identifier = str(
            uuid5(NAMESPACE_URL, f"openagent:{kind}:{definition['id']}:{occurrence}")
        )
        session_id = f"automation:{kind}:{definition['id']}:{occurrence}"
        context = await self.service.automations.resolve(
            kind, canonical, str(occurrence), session_id
        )
        if kind == "event":
            identifier = await self._event_attempt(identifier, context)
        parent = current_run_id()
        if parent:
            caller = current_execution_context()
            if caller is not None and caller.deferred and (
                caller.authority != context.authority
                or caller.initiator != context.initiator
                or caller.audience != context.audience
            ):
                raise PermissionError("Automation target belongs to another principal boundary")
            context = replace(context, parent_run_id=parent)
        if projection_run_id is not None:
            await self.service.automations.authorize_run_projection(kind, projection_run_id, context)
        # Deadline remains explicit and separate from delivery/accept timeouts.
        timeout = _runtime_deadline_seconds(
            self.service.agent.config,
            kind,
            canonical,
        )
        request = RunRequest(
            identifier,
            session_id,
            identifier,
            canonical_json(
                {
                    "kind": kind,
                    "definition_id": definition["id"],
                    "digest": definition_digest(kind, canonical),
                    "occurrence_id": str(occurrence),
                    "payload": payload,
                }
            ),
            deadline_seconds=timeout,
        )
        submitted = False
        learning = getattr(self.service, "owner_learning", None)
        if scheduled and kind == "task" and not parent and learning:
            from openagent_server import task_learning

            await task_learning.begin(
                learning, identifier, context, canonical["id"], definition_digest(kind, canonical)
            )
            if canonical.get("model") in learning.reserves:
                learning.scheduled_parents[identifier] = (context, canonical["model"])
        try:
            await self.service.runtime.execute_operation(
                request, context, _Operation(operation)
            )
            submitted = True
            record = await self.service.runtime.wait(identifier, context)
            if record.status == "timed_out" and projection_run_id and kind != "event":
                # Inner executors see CancelledError for a Runtime deadline.
                # Its canonical outcome distinguishes that from a user stop.
                update = {
                    "task": self.service.agent.memory_db.update_task_run,
                    "workflow": self.service.agent.memory_db.update_workflow_run,
                }[kind]
                await update(
                    projection_run_id, status="timed_out", finished_at=time.time(),
                    error="Automation runtime deadline exceeded",
                )
            if record.status != "success":
                raise RuntimeError(f"Automation run ended with status {record.status}")
            return record.output
        finally:
            if learning and scheduled:
                learning.task_hints.pop(identifier, None)
                learning.scheduled_parents.pop(identifier, None)
            if submitted and kind == "task":
                from openagent_core.memory.schedule import is_one_shot_expression

                if is_one_shot_expression(canonical.get("cron_expression")):
                    try:
                        await self.service.automations.complete_occurrence(context)
                    except Exception as error:  # noqa: BLE001 - bounded fallback expires
                        elog(
                            "automation.one_shot_grant_cleanup_failed",
                            level="warning",
                            definition_id=canonical["id"],
                            error_type=type(error).__name__,
                        )

    async def _event_attempt(self, identifier, context):
        """Run ID of the attempt this dispatch of an event delivery belongs to.

        A delivery keeps one run, so a replay returns its stored outcome and
        repeats nothing. Only a deferred run, which declared that it changed
        nothing, gives way to a new one. The delivery's replay budget bounds
        how often that happens.
        """
        attempt, number = identifier, 1
        while True:
            try:
                record = await self.service.runtime.get_run(attempt, context)
            except LookupError:
                return attempt
            if record.status != "failed" or (
                (record.output or {}).get("error_type") != EventTurnDeferred.__name__
            ):
                return attempt
            attempt = str(uuid5(NAMESPACE_URL, f"{identifier}:attempt:{number}"))
            number += 1

    async def run_task(self, scheduler, task, *, trigger, request_id, payload, execute):
        occurrence = (
            task.get("_manual_request_id")
            or task.get("_preclaimed_run_id")
            or request_id
            or current_run_id()
            or str(uuid4())
        )
        run_id = str(
            task.get("_preclaimed_run_id")
            or uuid5(NAMESPACE_URL, f"task:{task['id']}:{occurrence}")
        )
        selected = {**task, "_runtime_run_id": run_id}

        async def operation():
            base_called = False
            async def base(value):
                nonlocal base_called
                base_called = True
                return await execute(
                    value, trigger=trigger, request_id=request_id, context=payload
                )

            chain = base
            for hook in reversed(tuple(self.task_hooks.values())):
                next_call = chain

                async def wrapped(value, hook=hook, next_call=next_call):
                    return await hook(value, next_call)

                chain = wrapped
            result = await chain(selected)
            projection = await scheduler.db.get_task_run(run_id)
            if not base_called:
                # Replacement hooks (notably auto-update) do not enter the
                # Core executor. Finalize their successful occurrence here,
                # before Runtime publication validates the task projection.
                # A delegated executor's missing/failed finalize must still
                # fail the check below, rather than being called successful.
                if projection is None:
                    await scheduler.db.add_task_run(
                        task_id=task["id"], trigger=trigger, run_id=run_id,
                    )
                    projection = await scheduler.db.get_task_run(run_id)
                if projection.get("status") == "running":
                    await scheduler._record_task_finish(
                        run_id, selected, status="success",
                        output="Completed by scheduled-task execution hook",
                    )
                    projection = await scheduler.db.get_task_run(run_id)
            if projection and projection.get("status") not in {
                "success",
                "completed",
                "skipped",
            }:
                raise RuntimeError("Scheduled task did not complete successfully")
            return result

        return await self._execute(
            "task", task, occurrence, operation, payload,
            projection_run_id=run_id, scheduled=trigger == "schedule" and not task.get("_manual_request_id"),
        )

    async def run_workflow(
        self,
        scheduler,
        wf,
        *,
        trigger,
        inputs,
        request_id,
        entry_node_id,
        run_id,
        execute,
    ):
        occurrence = run_id or request_id or current_run_id() or str(uuid4())
        identifier = run_id or str(
            uuid5(NAMESPACE_URL, f"workflow:{wf['id']}:{occurrence}")
        )

        async def operation():
            await execute(
                wf,
                trigger=trigger,
                inputs=inputs,
                request_id=request_id,
                entry_node_id=entry_node_id,
                run_id=identifier,
            )
            projection = await scheduler.db.get_workflow_run(identifier)
            if projection and projection.get("status") not in {
                "success",
                "completed",
                "skipped",
            }:
                raise RuntimeError("Workflow did not complete successfully")
            return projection

        return await self._execute(
            "workflow",
            wf,
            occurrence,
            operation,
            {"inputs": inputs, "entry_node_id": entry_node_id},
            projection_run_id=identifier,
        )

    async def unattended_run_failed(self, kind, definition, run):
        """Tell the person a schedule runs for that it stopped working.

        Core calls this once per streak of failures, when no retry is left. The
        stored error is a diagnostic; the notice only names its public reason.
        """
        notices = getattr(self.service, "notices", None)
        owner = await self.service.automations.run_owner(
            "task" if kind == "scheduled_task" else kind, run["id"])
        if notices is None or owner is None:
            elog("automation.failure_unreported", level="warning", kind=kind,
                 definition_id=definition["id"], run_id=run["id"])
            return
        from openagent_core.core.public_errors import classify_run_error
        from openagent_core.memory.schedule import is_one_shot_expression

        name = " ".join(str(definition.get("name") or "Automation").split())[:80]
        # A workflow is scheduled by the block that started it.
        schedule = definition if kind == "scheduled_task" else next(
            (node.get("config") or {} for node in (definition.get("graph") or {}).get("nodes", [])
             if node["id"] == run.get("entry_node_id")), {})
        once = is_one_shot_expression(schedule.get("cron_expression") or "")
        reason = classify_run_error(RuntimeError(str(run.get("error") or ""))).public_message
        added = await notices.add(
            *owner, id=str(uuid5(NAMESPACE_URL, f"openagent:notice:failed:{kind}:{run['id']}")),
            title=f"“{name}” did not complete",
            body=f"{reason} " + (
                "It will not run again on its own." if once else
                "It stays scheduled, and you will not be told again until it has worked once."),
            kind=kind, definition_id=definition["id"], run_id=run["id"],
        )
        gateway = getattr(self.service, "gateway", None)
        if added and hasattr(gateway, "broadcast_resource"):
            await gateway.broadcast_resource("notice", "created")

    async def run_event(
        self,
        *,
        agent,
        db,
        scheduler,
        event,
        payload,
        delivery_id,
        source,
        broadcast,
        execute,
    ):
        async def operation():
            result = await execute(
                agent=agent,
                db=db,
                scheduler=scheduler,
                event=event,
                payload=payload,
                delivery_id=delivery_id,
                source=source,
                broadcast=broadcast,
            )
            if result and result.get("status") not in {
                "success",
                "completed",
                "skipped",
            }:
                error = EventTurnDeferred if result.get("safe_to_rerun") else RuntimeError
                raise error("Event action did not complete successfully")
            return result

        # The delivery's claim lease must stay alive for the whole dispatch,
        # not only while Core's action body runs. Core starts its heartbeat
        # inside ``_execute_event``, i.e. after grant resolution, Runtime
        # admission, durable acceptance and pre-execution authorization, and
        # it reads its cadence from the Runtime environment while the claim
        # stamped ``claim_expires`` from the dispatcher's environment. A
        # delivery claimed by the Scheduler drain therefore had no owner beat
        # for that window and ``reap_expired_event_leases`` could re-enqueue a
        # healthy turn; its replay then reused the deterministic run ID and
        # returned the first record. Beat from here, in the claim's own
        # environment, until the Runtime record has been observed. Core's
        # inner beat is harmless alongside it (same row, same owner).
        from openagent_core.core.event_dispatcher import (
            _start_lease_heartbeat,
            _stop_lease_heartbeat,
        )

        heartbeat = (
            _start_lease_heartbeat(db, delivery_id)
            if db is not None and delivery_id
            else None
        )
        try:
            return await self._execute(
                "event", event, delivery_id, operation, payload, projection_run_id=delivery_id,
            )
        finally:
            await _stop_lease_heartbeat(heartbeat)
