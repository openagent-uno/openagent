"""One authorized definition-management path for standalone REST and MCP."""

from __future__ import annotations
import asyncio
import time
from uuid import uuid4
from contextlib import nullcontext
from openagent_core.automation import AutomationRepository, durable_module_references
from openagent_core.contracts import ResourceRef, require_authorized
from openagent_core.core.logging import elog
from openagent_core.runtime import current_execution_context, execution_scope
from openagent_server.automation_authority import definition_digest
from openagent_server.management_access import MANAGE_AUTOMATION_DEFINITION, MEMBER_AUTOMATION

_MUTATIONS = {
    "scheduled_task": frozenset(
        {
            "create_scheduled_task",
            "create_one_shot_task",
            "update_scheduled_task",
            "delete_scheduled_task",
        }
    ),
    "event": frozenset(
        {
            "create_event",
            "update_event",
            "enable_event",
            "disable_event",
            "rotate_event_secret",
            "delete_event",
            "guarded_update_event",
        }
    ),
    "workflow": frozenset(
        {
            "create_workflow",
            "update_workflow",
            "delete_workflow",
            "add_block",
            "update_block",
            "remove_block",
            "connect_blocks",
            "disconnect_blocks",
        }
    ),
}
_KIND = {"scheduled_task": "task", "event": "event", "workflow": "workflow"}
_TABLE = {
    "scheduled_task": "scheduled_tasks",
    "event": "events",
    "workflow": "workflow_tasks",
}


async def park_retired_observability_tasks(db):
    """Stop previously seeded observability tasks without erasing run history."""
    retired = {"quality-scorer", "quality-digest", "cost-observability"}
    for task in await db.get_tasks(enabled_only=True):
        if task["name"] in retired:
            await db.update_task(task["id"], enabled=0, next_run=None)


class AutomationRevisionChanged(ValueError):
    """The reviewed digest no longer names the current persisted revision."""


class NativeAutomationManagement:
    def __init__(self, service):
        self.service = service
        self.repository = AutomationRepository(service.agent.memory_db.db_path)

    async def references_for_removed_modules(self, removed_modules, **_profiles):
        return await durable_module_references(self.repository, removed_modules)

    @staticmethod
    async def _definitions(connection, kind):
        cursor = await connection.execute(f"SELECT * FROM {_TABLE[kind]}")
        return {row["id"]: dict(row) for row in await cursor.fetchall()}

    async def _check_definition_session(self, kind, definition, context, *, shared=False, action="session.admin"):
        if kind != "scheduled_task":
            return
        from openagent_core.core.builtin_tasks import BUILTIN_TASK_NAMES

        if shared and definition.get("name") in BUILTIN_TASK_NAMES:
            raise LookupError("Automation not found")
        target = definition.get("target_session_id")
        if target and not await self.service.authorizer.authorize(
            context, action, ResourceRef("session", context.tenant_id, target),
        ):
            raise LookupError("Automation not found")

    async def _check_shared_definition(self, kind, definition, context):
        await self._check_definition_session(kind, definition, context, shared=True)
        if kind == "event" and definition.get("enabled"):
            target_kind = {"scheduled_task": "task", "workflow": "workflow"}.get(definition["action_kind"])
            if target_kind and await self.service._active_grant_owner(
                target_kind, definition["action_ref"],
            ) != context.initiator:
                raise PermissionError("Approve the target automation with your own account")

    async def mutate(self, kind, operation, context, *, shared=False):
        if kind not in _KIND:
            raise ValueError("Unknown automation kind")
        await require_authorized(
            self.service.authorizer,
            context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind),
        )
        if (
            current_execution_context() is not None
            and current_execution_context() != context
        ):
            raise PermissionError("Management cannot replace an active turn identity")
        scope = (
            nullcontext()
            if current_execution_context() is not None
            else execution_scope(
                self.service.runtime, context, "management-" + str(uuid4())
            )
        )
        with scope:
            async with self.repository.transaction() as connection:
                before = await self._definitions(connection, kind)
                result = await operation(self.repository.definition_store(connection))
                await self._capture_changes(connection, kind, before, context, shared=shared)
                return result

    async def _capture_changes(self, connection, kind, before, context, *, shared=False):
        after = await self._definitions(connection, kind)
        for identifier in before.keys() - after.keys():
            await self._check_definition_session(kind, before[identifier], context, shared=shared)
            await self.service.automations.revoke(
                _KIND[kind], identifier, context, connection=connection, shared=shared,
            )
        for identifier, definition in after.items():
            old = before.get(identifier)
            if old != definition:
                if old is not None:
                    await self._check_definition_session(kind, old, context, shared=shared)
                if shared:
                    await self._check_shared_definition(kind, definition, context)
                else:
                    await self._check_definition_session(kind, definition, context)
            if (
                old is None
                or definition_digest(_KIND[kind], old)
                != definition_digest(_KIND[kind], definition)
                or old.get("enabled") != definition.get("enabled")
            ):
                await self.service.automations.capture(
                    _KIND[kind], definition, context, connection=connection, shared=shared,
                )

    async def call(self, kind, name, arguments, context):
        if kind not in _KIND:
            raise ValueError("Unknown automation kind")
        mutation = name in _MUTATIONS[kind]
        execution = {
            "run_scheduled_task_now": ("get_scheduled_task", "task_id"),
            "run_workflow": ("get_workflow", "id_or_name"),
            "trigger_event": ("get_event", "id_or_slug"),
            "trigger_events": ("get_event", "id_or_slug"),
        }.get(name)
        delegated_execution = bool(
            execution is not None and context.deferred and context.delegation_id
        )
        if delegated_execution:
            # A durable automation does not inherit the owner's broad
            # automation.read permission. It may still compose with another
            # exact, separately approved automation. Validate both grants and
            # their principal boundary below instead of opening the whole
            # management catalog to the unattended run.
            if not await self.service.automations.validate(context):
                raise PermissionError("Automation delegation is revoked")
        else:
            await require_authorized(
                self.service.authorizer,
                context,
                "automation.manage" if mutation else "automation.read",
                ResourceRef("automation", context.tenant_id, kind),
            )
        if (
            current_execution_context() is not None
            and current_execution_context() != context
        ):
            raise PermissionError("Management cannot replace an active turn identity")
        scope = (
            nullcontext()
            if current_execution_context() is not None
            else execution_scope(
                self.service.runtime, context, "management-" + str(uuid4())
            )
        )
        with scope:
            if not mutation:
                if execution is not None:
                    getter, key = execution
                    row = await self.repository.call(
                        kind, getter, {key: arguments[key]}, context, atomic=False
                    )
                    definition = await self.service.automations.definition(
                        _KIND[kind], row["id"]
                    )
                    await self._check_definition_session(kind, definition, context)
                    admitted = await self.service.automations.resolve(
                        _KIND[kind], definition, "manual-admission", context.session_id
                    )
                    if (
                        admitted.authority != context.authority
                        or admitted.initiator != context.initiator
                        or admitted.audience != context.audience
                    ):
                        raise PermissionError(
                            "Automation target belongs to another principal boundary"
                        )
                    return await self._run_from_tool(kind, name, definition, arguments, admitted)
                if name in {"stop_scheduled_task", "stop_workflow"}:
                    return await self._stop_from_tool(kind, context, arguments)
                result = await self.repository.call(kind, name, dict(arguments), context, atomic=False)
                if kind == "scheduled_task":
                    if name == "get_scheduled_task":
                        await self._check_definition_session(kind, result, context, action="session.read")
                    elif name == "list_scheduled_tasks":
                        visible = []
                        for row in result["results"]:
                            try:
                                await self._check_definition_session(kind, row, context, action="session.read")
                            except LookupError:
                                continue
                            visible.append(row)
                        result["results"] = visible
                if name in {"list_workflow_runs", "get_workflow_run", "list_event_deliveries"}:
                    rows = result["results"] if isinstance(result, dict) and "results" in result else (
                        result if isinstance(result, list) else [result]
                    )
                    visible = await self._tool_visible_runs(kind, rows, context)
                    if isinstance(result, list):
                        return visible
                    if "results" in result:
                        return {**result, "results": visible}
                    if not visible:
                        raise LookupError("Automation run not found")
                return result
            async with self.repository.transaction() as connection:
                before = await self._definitions(connection, kind)
                result = await self.repository.call(
                    kind, name, dict(arguments), context
                )
                await self._capture_changes(connection, kind, before, context)
                return result

    async def _run_from_tool(self, kind, name, definition, arguments, admitted):
        from openagent_server.gateway.api.scheduled_tasks import _serialize_run
        from openagent_server.gateway.api.workflow_tasks import _decorate_run

        identifier = definition["id"]
        db = self.service.agent.memory_db
        async with self.repository.transaction() as conn:
            store = self.repository.definition_store(conn)
            if kind == "event":
                payloads = arguments["payloads"] if name == "trigger_events" else [arguments.get("payload")]
                run_ids = [
                    await store.add_event_delivery(event_id=identifier, source="agent", payload=payload, claimed=False)
                    for payload in payloads
                ]
            elif kind == "workflow":
                run_ids = [await store.enqueue_workflow_run_request(
                    workflow_id=identifier, trigger="ai", inputs=arguments.get("inputs"),
                )]
            else:
                run_ids = [await store.enqueue_task_run_request(task_id=identifier, trigger="ai")]
            for run_id in run_ids:
                await self.service.automations.bind_run(
                    conn, _KIND[kind], run_id, admitted.delegation_id, admitted.initiator,
                )

        if name == "trigger_events":
            return {"delivery_ids": run_ids, "count": len(run_ids), **({"status": "received"} if run_ids else {})}
        run_id, = run_ids
        wait = arguments.get("wait", True)
        timeout = arguments.get("timeout_s", 120 if kind == "event" else 300)
        if kind == "event":
            if not wait:
                return {"delivery_id": run_id, "status": "received"}
            return await _await_tool_run(db.get_event_delivery, run_id, timeout, wait=True)
        getter, serialize = (
            (db.get_task_run, _serialize_run) if kind == "scheduled_task" else (db.get_workflow_run, _decorate_run)
        )
        row = await _await_tool_run(getter, run_id, timeout, wait=wait)
        if wait:
            return serialize(row)
        result = {"run_id": run_id, "status": "running"}
        if kind == "scheduled_task":
            result.update(task_id=identifier, name=definition["name"])
        return result

    async def _tool_visible_runs(self, kind, rows, context, *, permission="view", legacy_admin=False):
        if not rows:
            return []
        from openagent_core.memory.operational.access import AccessContext

        # These calls already carry a host-verified private execution identity.
        principal = context.initiator
        aliases = frozenset({principal.key, f"{principal.kind}:{principal.subject_id}"})
        access = AccessContext(
            principal.tenant_id, f"{principal.kind}:{principal.subject_id}", principal.kind,
            principal.subject_id, "", aliases, frozenset((principal.kind, alias) for alias in aliases),
        )
        async with self.repository.session() as conn:
            return await _visible_runs(
                conn, access, rows, kind, permission=permission, legacy_admin=legacy_admin,
            )

    async def _stop_from_tool(self, kind, context, arguments):
        from openagent_core.workflow.cancel import await_runs_terminal
        from openagent_server.gateway.api.scheduled_tasks import _await_task_runs_terminal

        task = kind == "scheduled_task"
        getter, key = ("get_scheduled_task", "task_id") if task else ("get_workflow", "id_or_name")
        definition = await self.repository.call(kind, getter, {key: arguments[key]}, context, atomic=False)
        await self._check_definition_session(kind, definition, context)
        db = self.service.agent.memory_db
        candidates = await _cancellable_runs(db, kind, definition["id"], arguments.get("run_id"))
        visible = await self._tool_visible_runs(kind, candidates, context, permission="admin", legacy_admin=True)
        stopped = await self.service.automation_runtime.cancel_runs(
            kind, definition["id"], [row["id"] for row in visible],
        )
        if arguments.get("wait", True):
            timeout = arguments.get("timeout_s", 30)
            if task:
                runs = await _await_task_runs_terminal(db, stopped, timeout_s=timeout)
            else:
                runs = await await_runs_terminal(await db._ensure_connected(), stopped, timeout_s=timeout)
        else:
            runs = [{"id": run_id, "status": "cancelling"} for run_id in stopped]
        return {
            "task_id" if task else "workflow_id": definition["id"],
            "name": definition["name"], "stopped": stopped, "count": len(stopped), "runs": runs,
        }

    async def review_authorization(self, kind, identifier, context, *, shared=False):
        """Return one exact reviewable revision without granting it."""
        if kind not in _KIND:
            raise ValueError("Unknown automation kind")
        await require_authorized(
            self.service.authorizer,
            context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind),
        )
        definition = await self.service.automations.definition(
            _KIND[kind], identifier,
        )
        await self._check_definition_session(kind, definition, context, shared=shared)
        # Webhook credentials authenticate callers; they are never part of the
        # review payload or the behavioral digest.
        visible = {
            key: value
            for key, value in definition.items()
            if key not in {"secret_enc", "secret_hint"}
        }
        authorized = await self.service.automation_execution.definition_authorized(
            _KIND[kind], definition,
        )
        # A grant covers only the durable capability sources that existed when
        # it was approved. Sources added later (a new MCP, the host computer's
        # tools after an upgrade) stay unreachable for scheduled runs until the
        # owner approves again; report the drift so the review can say so.
        granted = await self.service.automations.granted_sources(
            _KIND[kind], definition, principal=context.initiator,
        )
        if granted is None:
            authorized = False
        scope = (
            nullcontext()
            if current_execution_context() is not None
            else execution_scope(
                self.service.runtime, context, "management-" + str(uuid4())
            )
        )
        with scope:
            grantable = await self.service.automations.grantable_sources(context)
        missing = sorted(set(grantable) - set(granted or ()))
        return {
            "definition": visible,
            "digest": definition_digest(_KIND[kind], definition),
            "authorized": authorized,
            "capabilities": {
                "granted": granted or [],
                "grantable": grantable,
                "missing": missing if authorized else [],
            },
        }

    @staticmethod
    async def _reconcile_schedule_cursor(connection, kind, definition):
        """Project stale recurring cursors forward when a revision is approved.

        A historical definition can have been paused for weeks. Granting it
        must not launch every installation's entire backlog at once. Recurring
        schedules resume at their next future slot; explicit one-shot entries
        remain due because their single requested occurrence is intentional.
        Queued task/workflow requests and event deliveries are untouched: they
        already have durable occurrence IDs and can safely resume exactly once.
        """
        from openagent_core.memory.schedule import (
            is_one_shot_expression,
            next_run_for_expression,
        )

        now = time.time()
        reconciled = 0
        if kind == "scheduled_task":
            expression = definition.get("cron_expression") or ""
            if (
                definition.get("enabled", True)
                and expression
                and not is_one_shot_expression(expression)
                and (
                    definition.get("next_run") is None
                    or float(definition["next_run"]) <= now
                )
            ):
                await connection.execute(
                    "UPDATE scheduled_tasks SET next_run=?,updated_at=? WHERE id=?",
                    (
                        next_run_for_expression(
                            expression, now, definition.get("timezone") or None,
                        ),
                        now,
                        definition["id"],
                    ),
                )
                reconciled = 1
        elif kind == "workflow":
            cursor = await connection.execute(
                "SELECT id,cron_expression,next_run_at,timezone "
                "FROM workflow_schedules WHERE workflow_id=? AND enabled=1",
                (definition["id"],),
            )
            for schedule in await cursor.fetchall():
                expression = schedule["cron_expression"] or ""
                if (
                    expression
                    and not is_one_shot_expression(expression)
                    and (
                        schedule["next_run_at"] is None
                        or float(schedule["next_run_at"]) <= now
                    )
                ):
                    await connection.execute(
                        "UPDATE workflow_schedules SET next_run_at=?,updated_at=? "
                        "WHERE id=?",
                        (
                            next_run_for_expression(
                                expression, now, schedule["timezone"] or None,
                            ),
                            now,
                            schedule["id"],
                        ),
                    )
                    reconciled += 1
        return reconciled

    async def approve_authorization(self, kind, identifier, digest, context, *, sources=None, shared=False):
        """Grant only the enabled definition revision named by ``digest``."""
        if kind not in _KIND:
            raise ValueError("Unknown automation kind")
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError("Supply the exact digest returned by revision review")
        await require_authorized(
            self.service.authorizer,
            context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind),
        )
        if (
            current_execution_context() is not None
            and current_execution_context() != context
        ):
            raise PermissionError("Management cannot replace an active turn identity")
        scope = (
            nullcontext()
            if current_execution_context() is not None
            else execution_scope(
                self.service.runtime, context, "management-" + str(uuid4())
            )
        )
        with scope:
            async with self.repository.transaction() as connection:
                definition = await self.service.automations.definition(
                    _KIND[kind], identifier, connection=connection,
                )
                if shared:
                    await self._check_shared_definition(kind, definition, context)
                else:
                    await self._check_definition_session(kind, definition, context)
                current_digest = definition_digest(_KIND[kind], definition)
                if current_digest != digest:
                    raise AutomationRevisionChanged(
                        "Automation changed since review"
                    )
                if not definition.get("enabled", True):
                    raise ValueError(
                        "Enable the definition before approving scheduled execution"
                    )
                grant = await self.service.automations.capture(
                    _KIND[kind], definition, context, connection=connection, sources=sources, shared=shared,
                )
                reconciled = await self._reconcile_schedule_cursor(
                    connection, kind, definition,
                )
        elog(
            "automation.authorization_granted",
            kind=kind,
            definition_id=identifier,
            schedules_reconciled=reconciled,
        )
        gateway = self.service.gateway
        broadcaster = getattr(gateway, "broadcast_resource", None)
        if callable(broadcaster):
            resource = {
                "scheduled_task": "scheduled_task",
                "workflow": "workflow",
                "event": "event",
            }[kind]
            await broadcaster(resource, "updated", identifier)
        return {
            "delegation_id": grant,
            "digest": digest,
            "authorized": True,
            "schedules_reconciled": reconciled,
        }

    async def capture_current_authorizations(self, kind, identifiers, context):
        """Capture revisions produced by one explicit authenticated action.

        Product-owned built-ins are written by config synchronizers rather
        than the public automation CRUD tools. A user PATCHing that config is
        still an explicit management action, so capture the resulting exact
        revisions under the same verified principal. Startup synchronization
        never calls this method and therefore cannot adopt historical rows.
        """
        if kind not in _KIND:
            raise ValueError("Unknown automation kind")
        await require_authorized(
            self.service.authorizer,
            context,
            "automation.manage",
            ResourceRef("automation", context.tenant_id, kind),
        )
        if (
            current_execution_context() is not None
            and current_execution_context() != context
        ):
            raise PermissionError("Management cannot replace an active turn identity")
        scope = (
            nullcontext()
            if current_execution_context() is not None
            else execution_scope(
                self.service.runtime, context, "management-" + str(uuid4())
            )
        )
        results = []
        with scope:
            async with self.repository.transaction() as connection:
                for identifier in dict.fromkeys(identifiers):
                    definition = await self.service.automations.definition(
                        _KIND[kind], identifier, connection=connection,
                    )
                    grant = await self.service.automations.capture(
                        _KIND[kind], definition, context, connection=connection,
                    )
                    reconciled = await self._reconcile_schedule_cursor(
                        connection, kind, definition,
                    )
                    results.append({
                        "id": identifier,
                        "authorized": grant is not None,
                        "schedules_reconciled": reconciled,
                    })
        return results


async def bind_manual_request(request, kind, definition, run_id):
    from aiohttp import web

    service = request.app["gateway"].runtime_service
    context = await service.context(request, "__automation_management__")
    try:
        await service.automations.bind_manual_run(
            kind, definition, run_id, context, shared=bool(request.get(MEMBER_AUTOMATION)),
        )
    except PermissionError as error:
        raise web.HTTPConflict(text=str(error)) from None


_RUN_RESOURCES = {
    "scheduled_task": ("scheduled_run", "scheduled_definition", "task_id"),
    "workflow": ("workflow_run", "workflow_definition", "workflow_id"),
    "event": ("event_delivery", "event_definition", "event_id"),
}


async def _await_tool_run(get_run, run_id, timeout, *, wait):
    deadline = time.monotonic() + (timeout if wait else min(timeout, 60))
    while time.monotonic() < deadline:
        row = await get_run(run_id)
        if row and (not wait or row["status"] not in {"received", "queued", "starting", "running", "cancelling"}):
            return row
        await asyncio.sleep(0.25)
    raise TimeoutError(f"Automation {run_id!r} did not reach the requested state within {timeout}s")


async def visible_automation_runs(request, db, rows, kind, *, permission="view"):
    from openagent_server.gateway.api.sessions import _authenticated_access

    if not rows:
        return []
    conn, access, problem = await _authenticated_access(request, db)
    if problem is not None:
        return []
    return await _visible_runs(
        conn, access, rows, kind, permission=permission, legacy_admin=not request.get(MEMBER_AUTOMATION),
    )


async def _visible_runs(conn, access, rows, kind, *, permission, legacy_admin):
    from openagent_core.memory.operational.access import resource_is_visible
    from openagent_server.gateway.api.operational import _automation_acl_row, _session_acl_row

    resource_type, parent_type, parent_key = _RUN_RESOURCES[kind]
    visible = []
    for row in rows:
        acl = await _automation_acl_row(
            conn, access, resource_type, row["id"], (parent_type, row[parent_key]),
        )
        if acl["provenance"] == "legacy_unattributed":
            if row.get("session_id"):
                session = await _session_acl_row(conn, row["session_id"])
                if session is None or not await resource_is_visible(conn, session, access, permission=permission):
                    continue
            elif permission == "admin" and not legacy_admin:
                continue
        elif not await resource_is_visible(conn, acl, access, permission=permission):
            continue
        visible.append(row)
    return visible


async def _cancellable_runs(db, kind, definition_id, run_id):
    if run_id is not None:
        row = await db.get_workflow_run(run_id)
        return [row] if row and row["workflow_id"] == definition_id else []

    list_runs = db.list_task_runs if kind == "scheduled_task" else db.list_workflow_runs
    rows = []
    for status in ("queued", "starting", "running"):
        rows.extend(await list_runs(definition_id, limit=-1, status=status))
    return rows


async def cancel_automation_runs(request, scheduler, kind, definition_id, *, run_id=None):
    db = scheduler.db
    rows = await _cancellable_runs(db, kind, definition_id, run_id)
    visible = await visible_automation_runs(request, db, rows, kind, permission="admin")
    return await request.app["gateway"].runtime_service.automation_runtime.cancel_runs(
        kind, definition_id, [row["id"] for row in visible],
    )


async def mutate_request(request, kind, operation):
    from aiohttp import web
    import sqlite3

    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None:
        raise web.HTTPServiceUnavailable(text="Automation management is not ready")
    try:
        context = await service.context(request, "__automation_management__")
        return await service.automation_management.mutate(
            kind, operation, context, shared=bool(request.get(MEMBER_AUTOMATION)),
        )
    except PermissionError:
        raise web.HTTPForbidden(text="Automation revision is not authorized") from None
    except sqlite3.IntegrityError:
        raise web.HTTPConflict(
            text="An automation with this identifier already exists"
        ) from None
    except LookupError:
        raise web.HTTPNotFound(text="Automation not found") from None
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None


async def authorized_definition_ids(request, kind):
    """Return authorized IDs for a REST projection, or ``None`` while offline.

    Read-only/local inspection modes intentionally expose durable definitions
    without starting the runtime. In that case callers omit the status rather
    than claiming either approval or denial. A live runtime always projects an
    explicit answer.
    """
    service = getattr(request.app["gateway"], "runtime_service", None)
    execution = getattr(service, "automation_execution", None)
    if execution is None:
        return None
    return set(await execution.authorized_definition_ids(_KIND[kind]))


async def handle_authorize(request):
    """Approve exactly the reviewed historical definition, without rewriting it."""
    from aiohttp import web

    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None:
        raise web.HTTPServiceUnavailable(text="Automation management is not ready")
    kind = request.match_info["kind"]
    if kind not in _KIND:
        raise web.HTTPNotFound()
    try:
        body = await request.json()
        if (
            not isinstance(body, dict)
            or "digest" not in body or set(body) - {"digest", "sources"}
            or not isinstance(body["digest"], str)
        ):
            raise ValueError("Supply the exact digest of the reviewed definition")
        if "sources" in body and not isinstance(body["sources"], list):
            raise ValueError("sources must be an array of nonempty source IDs")
        context = await service.context(request, "__automation_management__")
        result = await service.automation_management.approve_authorization(
            kind, request.match_info["id"], body["digest"], context, sources=body.get("sources"),
            shared=bool(request.get(MEMBER_AUTOMATION)),
        )
        return web.json_response(result)
    except AutomationRevisionChanged as error:
        raise web.HTTPConflict(text=str(error)) from None
    except PermissionError:
        raise web.HTTPForbidden(text="Automation revision is not authorized") from None
    except LookupError:
        raise web.HTTPNotFound() from None
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None


async def handle_authorization(request):
    """Expose the exact reviewable revision; authentication is enforced first."""
    from aiohttp import web

    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None:
        raise web.HTTPServiceUnavailable(text="Automation management is not ready")
    kind = request.match_info["kind"]
    if kind not in _KIND:
        raise web.HTTPNotFound()
    try:
        context = await service.context(request, "__automation_management__")
        return web.json_response(
            await service.automation_management.review_authorization(
                kind, request.match_info["id"], context,
                shared=bool(request.get(MEMBER_AUTOMATION)),
            )
        )
    except PermissionError:
        raise web.HTTPForbidden() from None
    except LookupError:
        raise web.HTTPNotFound() from None
