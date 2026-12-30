"""Scheduled tasks REST API — CRUD against the SQLite scheduler table.

GET    /api/scheduled-tasks              → { "tasks": [...] }
POST   /api/scheduled-tasks              → created task (201)
GET    /api/scheduled-tasks/{id}         → task | 404
PATCH  /api/scheduled-tasks/{id}         → updated task | 404
DELETE /api/scheduled-tasks/{id}         → { "ok": true, "id": "..." } | 404

All handlers operate on the same SQLite table the runtime Scheduler
reads from, so changes take effect within the scheduler's next tick
(~30s) without a process restart. Mirrors the tool signatures exposed
by openagent.mcp.servers.scheduler so the app, the CLI, and the agent's
own scheduler MCP all see identical data.

Read handlers use the agent's durable database directly, so definitions and
run history remain inspectable while background workers are intentionally
parked (for example in hermetic local E2E mode). Mutations and execution still
require the live ``Scheduler``: without it there is nothing to recompute
``next_run`` or reconcile enable-flips against, so the safe thing is to reject
writes rather than silently let rows drift.
"""

from __future__ import annotations

import asyncio
import time

from openagent_core.core.builtin_tasks import BUILTIN_TASK_NAMES
from openagent_core.core.execution_policy import (
    encode_execution_policy,
    normalize_execution_policy,
)
from openagent_core.core.logging import elog
from openagent_core.memory.schedule import decorate_scheduled_task, epoch_to_iso
from openagent_server.management_access import MEMBER_AUTOMATION


def _resolve_scheduler(request):
    """Return (scheduler, error_response). error_response is None on success."""
    from aiohttp import web

    gw = request.app["gateway"]
    scheduler = getattr(gw, "_scheduler", None)
    if scheduler is None:
        return None, web.json_response(
            {"error": "Scheduler is not running"},
            status=503,
        )
    return scheduler, None


def _resolve_read_db(request):
    """Return the durable task DB without requiring a live scheduler.

    The scheduler and agent normally share one ``MemoryDB``. Safe/local
    inspection modes intentionally omit the worker while retaining the DB, so
    GET endpoints must not infer that durable task state is unavailable merely
    because nothing is currently executing it.
    """
    from aiohttp import web

    gw = request.app["gateway"]
    scheduler = getattr(gw, "_scheduler", None)
    db = getattr(scheduler, "db", None)
    if db is None:
        agent = getattr(gw, "agent", None) or getattr(gw, "_agent", None)
        db = getattr(agent, "memory_db", None)
    if db is None:
        return None, web.json_response(
            {"error": "No database configured"},
            status=503,
        )
    return db, None


def _is_builtin(row: dict | None) -> bool:
    return bool(row and row.get("name") in BUILTIN_TASK_NAMES)


async def _can_access_task(request, db, row, *, permission="view"):
    if request.get(MEMBER_AUTOMATION) and _is_builtin(row):
        return False
    target = row.get("target_session_id")
    if not target:
        return True
    from .sessions import _authorized_session

    _, _, _, problem = await _authorized_session(request, db, target, permission=permission)
    return problem is None


async def _reject_if_builtin(scheduler, task_id: str):
    """Return (row, error_response). row is None on error.

    Built-in tasks (``dream-mode``, ``auto-update``)
    are seeded by ``AgentServer`` and managed via ``/api/config/<section>``;
    the gateway serves them read-only (list opt-in, get-by-id, run history)
    but returns 403 for every mutation. Centralised so any new handler added
    later inherits the policy without drift.
    """
    from aiohttp import web

    row = await scheduler.db.get_task(task_id)
    if row is None:
        return None, web.json_response(
            {"error": f"Task {task_id!r} not found"}, status=404,
        )
    if _is_builtin(row):
        return None, web.json_response(
            {"error": "Built-in tasks are managed via /api/config/<section>"},
            status=403,
        )
    return row, None


def _serialize(
    row: dict,
    *,
    running: bool = False,
    authorized_ids: set[str] | None = None,
    monitored: bool = False,
) -> dict:
    out = decorate_scheduled_task(row)
    # Whether a firing of this task is in flight right now (``running`` or
    # ``cancelling``). Drives the tile's Run-now ↔ Stop control. Defaults
    # false so callers that don't pass it (e.g. create/update responses,
    # which can't be mid-firing) keep the same shape.
    out["running"] = running
    if monitored:
        out["change_only"] = True
    if authorized_ids is not None:
        out["authorization_required"] = bool(
            out.get("enabled") and row["id"] not in authorized_ids
        )
    return out


def _monitored(request, task_id):
    agent = getattr(request.app["gateway"], "agent", None)
    return task_id in (getattr(getattr(agent, "extensions", None), "task_monitors", None) or {})


def _serialize_run(row: dict) -> dict:
    """Add ISO mirrors for the epoch timestamp columns — matches the
    ``_decorate_run`` helper on the workflow-runs endpoint."""
    out = dict(row)
    for key in ("started_at", "finished_at"):
        epoch = out.get(key)
        out[f"{key}_iso"] = epoch_to_iso(epoch) if epoch else None
    return out


async def handle_list(request):
    from aiohttp import web

    db, err = _resolve_read_db(request)
    if err is not None:
        return err

    enabled_only = request.query.get("enabled_only", "").lower() in ("1", "true", "yes")
    # Built-in tasks (``dream-mode``, ``auto-update``) are hidden from the
    # default list — they're managed via ``/api/config/<section>``, not this
    # CRUD surface, so the Scheduled-tasks management screen stays clean. The
    # sidebar's "Recent" activity feed opts in with ``?include_builtin=1`` so a
    # dream-mode firing surfaces there like any other scheduled run — its runs
    # are recorded in the same run history (vision §7/§12). Opt-in exposes
    # READ only; mutations still 403 via ``_reject_if_builtin``.
    include_builtin = request.query.get("include_builtin", "").lower() in ("1", "true", "yes")
    rows = await db.get_tasks(enabled_only=enabled_only)
    if not include_builtin:
        rows = [r for r in rows if not _is_builtin(r)]
    rows = [r for r in rows if await _can_access_task(request, db, r)]
    # ``?session_id=`` lists the loops that run inside one conversation.
    target = request.query.get("session_id", "").strip()
    if target:
        rows = [r for r in rows if r.get("target_session_id") == target]
    # One query for the whole list tells each tile whether a firing is in
    # flight (so it can show a Stop control instead of Run now).
    scheduler = getattr(request.app["gateway"], "_scheduler", None)
    running = await db.running_task_ids() if scheduler is not None else set()
    from openagent_server.automation_management import authorized_definition_ids
    authorized = await authorized_definition_ids(request, "scheduled_task")
    return web.json_response(
        {"tasks": [
            _serialize(
                r,
                running=r["id"] in running,
                monitored=_monitored(request, r["id"]),
                authorized_ids=authorized,
            )
            for r in rows
        ]}
    )


async def handle_get(request):
    from aiohttp import web

    db, err = _resolve_read_db(request)
    if err is not None:
        return err

    task_id = request.match_info["id"]
    row = await db.get_task(task_id)
    if row is None or not await _can_access_task(request, db, row):
        return web.json_response({"error": f"Task {task_id!r} not found"}, status=404)
    # Built-ins are READABLE by id — the activity feed's run screen and the
    # run-history title fetch resolve them here — but stay non-editable
    # (mutations 403 via ``_reject_if_builtin``).
    scheduler = getattr(request.app["gateway"], "_scheduler", None)
    running = await db.running_task_ids() if scheduler is not None else set()
    from openagent_server.automation_management import authorized_definition_ids
    authorized = await authorized_definition_ids(request, "scheduled_task")
    return web.json_response(_serialize(
        row,
        running=row["id"] in running,
        monitored=_monitored(request, row["id"]),
        authorized_ids=authorized,
    ))


async def handle_runs_list(request):
    """GET /api/scheduled-tasks/{id}/runs — per-firing execution history
    (newest first), the scheduled-task analogue of
    ``/api/workflows/{id}/runs``."""
    from aiohttp import web

    db, err = _resolve_read_db(request)
    if err is not None:
        return err

    task_id = request.match_info["id"]
    row = await db.get_task(task_id)
    if row is None or not await _can_access_task(request, db, row):
        return web.json_response({"error": f"Task {task_id!r} not found"}, status=404)
    # A built-in's run history is readable — dream-mode firings are recorded in
    # ``task_runs`` like any scheduled run, and the sidebar feed / run screen
    # read them here. Only the schedule itself is non-editable.

    limit = int(request.query.get("limit", 20))
    status = request.query.get("status") or None
    runs = await db.list_task_runs(task_id, limit=limit, status=status)
    from openagent_server.automation_management import visible_automation_runs

    visible = await visible_automation_runs(
        request, db, runs, "scheduled_task",
    )
    return web.json_response({"runs": [_serialize_run(r) for r in visible]})


async def handle_delivery(request):
    """Check or retry only one previously attempted destination."""
    from aiohttp import web
    from openagent_core.task_delivery import deliver, statuses
    from openagent_server.automation_management import visible_automation_runs, authorized_definition_ids

    service = getattr(request.app["gateway"], "runtime_service", None)
    db, err = _resolve_read_db(request)
    if err is not None:
        return err
    task_id, run_id = request.match_info["id"], request.match_info["run_id"]
    task, run = await db.get_task(task_id), await db.get_task_run(run_id)
    if (not service or not task or _is_builtin(task) or not run or run["task_id"] != task_id
            or not await _can_access_task(request, db, task, permission="admin")
            or not await visible_automation_runs(request, db, [run], "scheduled_task", permission="admin")):
        raise web.HTTPNotFound()
    authorized = await authorized_definition_ids(request, "scheduled_task")
    if task_id not in (authorized or set()) or not task.get("enabled"):
        raise web.HTTPForbidden()
    try:
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"destination"}:
            raise web.HTTPBadRequest()
        routes = (service.agent.extensions.task_deliveries or {}).get(task_id, ())
        matches = [r for r in routes if r.destination == body["destination"]]
        if len(matches) != 1:
            raise web.HTTPNotFound()
        ctx = await service.context(request, "__automation_management__")
        await deliver(db, ctx, task_id, run_id, matches[0], retry=True)
        return web.json_response({"deliveries": await statuses(db, run_id)})
    except PermissionError:
        raise web.HTTPForbidden() from None
    except ValueError:
        raise web.HTTPBadRequest() from None


async def handle_run(request):
    """Run an exact occurrence; HTTP timeouts detach without cancelling it."""
    from aiohttp import web
    from uuid import NAMESPACE_URL, uuid4, uuid5
    from openagent_core.contracts import IdempotencyConflict
    scheduler, error = _resolve_scheduler(request)
    if error is not None:
        return error
    existing, reject = await _reject_if_builtin(scheduler, request.match_info["id"])
    if reject is not None:
        return reject
    if not await _can_access_task(request, scheduler.db, existing, permission="admin"):
        raise web.HTTPNotFound()
    execution=getattr(scheduler,'execution_service',None)
    if execution is None or not await execution.definition_authorized('task',existing):
        return web.json_response({'error':'automation_authorization_required'},status=403)
    try:
        body=await request.json() if request.can_read_body else {}
        if not isinstance(body,dict):
            raise ValueError('Expected an object')
        request_key=body.get('request_id') or str(uuid4())
        if not isinstance(request_key,str) or not request_key or len(request_key)>200:
            raise ValueError('Invalid request_id')
        timeout=max(0,min(float(body.get('timeout_s',300)),960)) if body.get('wait',True) else 3
    except (ValueError,TypeError) as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    service = request.app["gateway"].runtime_service
    projection_id=str(uuid5(NAMESPACE_URL,f'task:{existing["id"]}:{request_key}'))
    from openagent_server.automation_management import bind_manual_request

    await bind_manual_request(request, "task", existing, projection_id)
    task = service.automation_runtime.launch("scheduled_task", existing, request_id=request_key)
    done,_=await asyncio.wait({task},timeout=timeout)
    if done:
        try:
            task.result()
        except IdempotencyConflict:
            return web.json_response({'error':'idempotency_conflict','run_id':projection_id},status=409)
        except PermissionError:
            return web.json_response({'error':'automation_authorization_changed','run_id':projection_id},status=403)
        except (Exception, asyncio.CancelledError):
            row=await scheduler.db.get_task_run(projection_id)
            if row is None:
                return web.json_response({'error':'runtime_execution_failed','run_id':projection_id},status=500)
    else:
        # Observe detached completion exceptions without turning request
        # disconnection into runtime cancellation.
        task.add_done_callback(lambda completed: completed.exception() if not completed.cancelled() else None)
    row=await scheduler.db.get_task_run(projection_id)
    await request.app['gateway'].broadcast_resource('scheduled_task','updated',existing['id'])
    if row is None or not done or row["status"] in {"queued", "starting", "running", "cancelling"}:
        return web.json_response({'run_id':projection_id,'request_id':request_key,'status':'running'},status=202)
    from openagent_server.automation_management import visible_automation_runs

    if not await visible_automation_runs(
        request, scheduler.db, (row,), "scheduled_task",
    ):
        raise web.HTTPNotFound()
    return web.json_response(_serialize_run(row))


async def _await_task_runs_terminal(db, run_ids: list[str], *, timeout_s: int):
    """Poll ``task_runs`` until each id leaves ``running`` / ``cancelling``,
    or the deadline passes. The scheduler's cancellation drain is the writer;
    a fresh read each pass sees its latest committed status. Returns
    ``[{id, status}]`` for every requested id."""
    deadline = time.monotonic() + max(1, timeout_s)
    while True:
        statuses: dict[str, str] = {}
        for rid in run_ids:
            row = await db.get_task_run(rid)
            statuses[rid] = row["status"] if row else "unknown"
        pending = [rid for rid in run_ids if statuses.get(rid) in ("running", "cancelling")]
        if not pending or time.monotonic() >= deadline:
            return [{"id": rid, "status": statuses.get(rid, "unknown")} for rid in run_ids]
        await asyncio.sleep(0.4)


async def handle_stop(request):
    """POST /api/scheduled-tasks/{id}/stop — hard-stop the currently-running
    firing(s) of a task. Body: ``{wait, timeout_s}``.

    Flags each in-flight firing ``cancelling`` (the same DB-backed hand-off
    the agent's ``stop_scheduled_task`` MCP tool uses); the scheduler cancels
    them within ~2s — aborting the agent turn and any in-flight model call —
    and records each run ``cancelled``. This stops the *current run* only; it
    does not change the schedule. With ``wait`` true (default) it polls until
    the firing(s) actually stop so the response reflects the real outcome.
    """
    from aiohttp import web

    scheduler, err = _resolve_scheduler(request)
    if err is not None:
        return err

    task_id = request.match_info["id"]
    existing, reject = await _reject_if_builtin(scheduler, task_id)
    if reject is not None:
        return reject

    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:
        body = {}
    wait = body.get("wait", True)
    timeout_s = int(body.get("timeout_s", 30))

    gw = request.app["gateway"]
    if not await _can_access_task(request, scheduler.db, existing, permission="admin"):
        raise web.HTTPNotFound()
    from openagent_server.automation_management import cancel_automation_runs

    flagged = await cancel_automation_runs(request, scheduler, "scheduled_task", task_id)
    # Reflect the cancelling state on subscribed clients right away.
    await gw.broadcast_resource("scheduled_task", "updated", task_id)

    if not flagged:
        return web.json_response({
            "task_id": task_id,
            "name": existing.get("name", ""),
            "stopped": [],
            "count": 0,
            "runs": [],
            "note": "No running firing to stop.",
        })

    elog("scheduled_task.stop", id=task_id, count=len(flagged))
    if wait:
        runs = await _await_task_runs_terminal(scheduler.db, flagged, timeout_s=timeout_s)
        # Re-broadcast so the tile drops its running/cancelling state.
        await gw.broadcast_resource("scheduled_task", "updated", task_id)
    else:
        runs = [{"id": rid, "status": "cancelling"} for rid in flagged]

    return web.json_response({
        "task_id": task_id,
        "name": existing.get("name", ""),
        "stopped": flagged,
        "count": len(flagged),
        "runs": runs,
    })


async def handle_create(request):
    from aiohttp import web
    from openagent_core.memory.schedule import (
        default_timezone_name,
        validate_schedule_expression,
        validate_timezone,
    )

    scheduler, err = _resolve_scheduler(request)
    if err is not None:
        return err

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    name = (body.get("name") or "").strip()
    cron_expression = (body.get("cron_expression") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    # Optional per-task model pin (a runtime_id). Empty/absent → default model.
    model = (body.get("model") or "").strip() or None
    try:
        execution_policy = normalize_execution_policy(body.get("execution_policy"))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    if not name:
        return web.json_response({"error": "name is required"}, status=400)
    if not cron_expression:
        return web.json_response({"error": "cron_expression is required"}, status=400)
    if not prompt:
        return web.json_response({"error": "prompt is required"}, status=400)

    # Optional IANA zone the cron is read in. Absent → the agent-wide
    # default; absent there too → UTC, i.e. the behaviour every task created
    # before this field existed still has.
    try:
        if "timezone" in body:
            timezone = (body.get("timezone") or "").strip() or None
            validate_timezone(timezone)
        else:
            timezone = default_timezone_name()
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    try:
        validate_schedule_expression(cron_expression, timezone)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    if name in BUILTIN_TASK_NAMES:
        return web.json_response(
            {"error": f"name {name!r} is reserved for a built-in task"},
            status=400,
        )

    # Optional conversation the task runs in (a session loop). The caller must
    # be able to administer that conversation, like changing its model.
    target_session_id = str(body.get("session_id") or "").strip() or None
    if target_session_id is not None:
        from openagent_server.gateway.api import sessions as sessions_api
        _conn, _access, _acl, problem = await sessions_api._authorized_session(
            request, scheduler.db, target_session_id, permission="admin")
        if problem is not None:
            return problem

    from openagent_server.automation_management import mutate_request
    async def create(store):
        from openagent_core.memory.schedule import next_run_for_expression
        next_run = next_run_for_expression(cron_expression, time.time(), timezone)
        loop = {"target_session_id": target_session_id} if target_session_id else {}
        task_id = await store.add_task(name,cron_expression,prompt,next_run=next_run,model=model,
                                     timezone=timezone,execution_policy=execution_policy,**loop)
        if body.get("enabled") is False:
            await store.update_task(task_id,enabled=False)
        return task_id
    task_id = await mutate_request(request,"scheduled_task",create)

    row = await scheduler.db.get_task(task_id)
    from .operational import claim_created_resource

    await claim_created_resource(request, "scheduled_definition", task_id)
    elog("scheduled_task.create", id=task_id, name=name)
    gw = request.app["gateway"]
    await gw.broadcast_resource("scheduled_task", "created", task_id)
    return web.json_response(_serialize(row), status=201)


async def handle_update(request):
    from aiohttp import web
    from openagent_core.memory.schedule import validate_schedule_expression, validate_timezone

    scheduler, err = _resolve_scheduler(request)
    if err is not None:
        return err

    task_id = request.match_info["id"]
    existing, reject = await _reject_if_builtin(scheduler, task_id)
    if reject is not None:
        return reject

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    updates: dict = {}
    cron_changed = False

    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            return web.json_response({"error": "name cannot be empty"}, status=400)
        if name in BUILTIN_TASK_NAMES:
            return web.json_response({"error": f"name {name!r} is reserved for a built-in task"}, status=400)
        updates["name"] = name

    if "prompt" in body:
        prompt = (body["prompt"] or "").strip()
        if not prompt:
            return web.json_response({"error": "prompt cannot be empty"}, status=400)
        updates["prompt"] = prompt

    if "model" in body:
        # Optional per-task model pin. An explicit empty string / null clears
        # it (firing reverts to the default/router model); a runtime_id sets it.
        updates["model"] = (body["model"] or "").strip() or None

    if "execution_policy" in body:
        try:
            updates["execution_policy_json"] = encode_execution_policy(
                body.get("execution_policy")
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    # Fall back to the task's stored zone so a cron edit keeps the zone and
    # a zone edit re-reads the stored cron.
    effective_tz = existing.get("timezone") or None
    if "timezone" in body:
        # Explicit null / "" clears the zone back to the UTC default; an IANA
        # name sets it.
        effective_tz = (body["timezone"] or "").strip() or None
        try:
            validate_timezone(effective_tz)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        updates["timezone"] = effective_tz
        # A zone change relocates every future fire, so it needs the same
        # next_run recompute a cron change gets.
        cron_changed = True

    if "cron_expression" in body:
        cron_expression = (body["cron_expression"] or "").strip()
        if not cron_expression:
            return web.json_response(
                {"error": "cron_expression cannot be empty"}, status=400
            )
        try:
            validate_schedule_expression(cron_expression, effective_tz)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        updates["cron_expression"] = cron_expression
        cron_changed = True

    enabled_change: bool | None = None
    if "enabled" in body:
        enabled_change = bool(body["enabled"])

    if not updates and enabled_change is None:
        return web.json_response(
            {"error": "No fields to update. Pass name, cron_expression, prompt, model, timezone, execution_policy, or enabled."},
            status=400,
        )

    from openagent_server.automation_management import mutate_request
    async def update(store):
        if enabled_change is not None:
            updates['enabled']=enabled_change
        if cron_changed or enabled_change is True:
            from openagent_core.memory.schedule import next_run_for_expression
            updates['next_run']=next_run_for_expression(updates.get('cron_expression',existing['cron_expression']),
                                                       time.time(),effective_tz)
        await store.update_task(task_id,**updates)
    await mutate_request(request,"scheduled_task",update)

    row = await scheduler.db.get_task(task_id)
    elog(
        "scheduled_task.update",
        id=task_id,
        fields=list(updates.keys()) + (["enabled"] if enabled_change is not None else []),
    )
    gw = request.app["gateway"]
    await gw.broadcast_resource("scheduled_task", "updated", task_id)
    return web.json_response(_serialize(row))


async def handle_delete(request):
    from aiohttp import web

    scheduler, err = _resolve_scheduler(request)
    if err is not None:
        return err

    task_id = request.match_info["id"]
    existing, reject = await _reject_if_builtin(scheduler, task_id)
    if reject is not None:
        return reject

    from openagent_server.automation_management import mutate_request
    await mutate_request(request,"scheduled_task",lambda store: store.delete_task(task_id))
    elog("scheduled_task.delete", id=task_id, name=existing.get("name", ""))
    gw = request.app["gateway"]
    await gw.broadcast_resource("scheduled_task", "deleted", task_id)
    return web.json_response({"ok": True, "id": task_id})


# ── Devices an automation may use ─────────────────────────────────────────────
# A connected device's tools serve its owner's own turns. The person who
# approved an automation can let it use one of their devices while that device
# is connected: GET lists the devices, PUT/DELETE .../devices/current add or
# withdraw the device making the request (only from that device).


async def _device_consent_target(request, *, require_device: bool):
    import json

    import aiosqlite
    from aiohttp import web
    from openagent_core.contracts import PrincipalRef
    from openagent_core.core.on_behalf_context import OnBehalfIdentity

    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None or not hasattr(service, "device_consents"):
        raise web.HTTPServiceUnavailable(text="Automation management is not ready")
    device_id = None
    if request.get("device_cert") is not None and request.get("auth_kind") == "device_cert":
        device_id = OnBehalfIdentity.from_certificate(
            request.get("device_cert"), auth_kind="device_cert").device_id
    if require_device and not device_id:
        raise web.HTTPForbidden(text="Only a signed-in device can lend itself to an automation")
    context = await service.context(request, "__automation_management__")
    task_id = request.match_info["id"]
    async with aiosqlite.connect(service.agent.memory_db.db_path) as conn:
        row = await (await conn.execute(
            "SELECT principal_json FROM standalone_automation_grants "
            "WHERE kind='task' AND definition_id=? AND revoked=0",
            (task_id,),
        )).fetchone()
    if row is None:
        raise web.HTTPConflict(text="This automation has no active approval")
    principal = PrincipalRef(**json.loads(row[0]))
    if principal != context.initiator:
        raise web.HTTPForbidden(text="Only the person who approved this automation can lend it a device")
    return service, principal, device_id, task_id


async def handle_devices_list(request):
    from aiohttp import web

    service, principal, device_id, task_id = await _device_consent_target(request, require_device=False)
    rows = await service.device_consents.devices(
        tenant_id=principal.tenant_id, owner=principal.subject_id, kind="task", definition_id=task_id)
    return web.json_response({
        "devices": rows,
        "this_device": device_id,
        "this_device_allowed": any(row["device_id"] == device_id for row in rows),
    })


async def handle_devices_allow_current(request):
    from aiohttp import web

    service, principal, device_id, task_id = await _device_consent_target(request, require_device=True)
    registry = getattr(request.app["gateway"], "capabilities", None)
    label = next((conn.device_label for conn in (registry.connections_for_owner(
        principal.tenant_id, principal.subject_id) if registry is not None else ())
        if conn.device_id == device_id), None)
    await service.device_consents.grant(
        tenant_id=principal.tenant_id, owner=principal.subject_id, device_id=device_id,
        kind="task", definition_id=task_id, device_label=label)
    for conn in (registry.connections_for_owner(principal.tenant_id, principal.subject_id)
                 if registry is not None else ()):
        if conn.device_id == device_id:
            await service.lend_consented_devices(conn)
    elog("scheduled_task.device_allowed", id=task_id, device_id=device_id)
    await request.app["gateway"].broadcast_resource("scheduled_task", "updated", task_id)
    return web.json_response({"ok": True, "device_id": device_id, "allowed": True})


async def handle_devices_withdraw_current(request):
    from aiohttp import web

    service, principal, device_id, task_id = await _device_consent_target(request, require_device=True)
    removed = await service.device_consents.revoke(
        tenant_id=principal.tenant_id, owner=principal.subject_id, device_id=device_id,
        kind="task", definition_id=task_id)
    service.revoke_automation_device("task", task_id, device_id)
    elog("scheduled_task.device_withdrawn", id=task_id, device_id=device_id, removed=removed)
    await request.app["gateway"].broadcast_resource("scheduled_task", "updated", task_id)
    return web.json_response({"ok": True, "device_id": device_id, "allowed": False})
