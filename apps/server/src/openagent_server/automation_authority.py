"""Durable standalone automation grants, separate from ephemeral device access."""

from __future__ import annotations
from contextlib import asynccontextmanager
from dataclasses import asdict
import hashlib
import json
import time
import uuid
import aiosqlite
from openagent_core.contracts import (
    ExecutionContext,
    PrincipalRef,
    ResourceRef,
    canonical_json,
    require_authorized,
)
from openagent_core.core.on_behalf_context import (
    OnBehalfIdentity,
    install_on_behalf_identity,
    reset_on_behalf_identity,
)

# Operational delivery clocks and webhook credentials never define authority.
# Every other persisted definition field is included, including unknown future
# fields, so a changed behavior cannot reuse a grant under an old digest.
_OPERATIONAL = frozenset(
    {
        "created_at",
        "updated_at",
        "last_run",
        "next_run",
        "last_run_at",
        "next_run_at",
        "last_triggered_at",
        "enabled",
        "secret_enc",
        "secret_hint",
    }
)


_OPTIONAL_WHEN_SET = frozenset({"target_session_id"})

_RUN_RESOURCE = {"task": "scheduled_run", "workflow": "workflow_run", "event": "event_delivery"}


def definition_digest(kind, definition):
    if kind not in {"task", "event", "workflow", "goal"} or not definition.get("id"):
        raise ValueError("A known persisted automation definition is required")
    value = {
        key: value
        for key, value in definition.items()
        if key not in _OPERATIONAL and not key.startswith("_")
        # Optional fields added after grants existed only count when set, so
        # adding the column leaves every existing digest (and grant) unchanged
        # while a set value is approved like any other field.
        and not (key in _OPTIONAL_WHEN_SET and value is None)
    }
    return hashlib.sha256(
        canonical_json({"version": 1, "kind": kind, "definition": value}).encode()
    ).hexdigest()


class NativeAutomationAuthority:
    def __init__(self, service):
        self.service = service
        self.db = service.agent.memory_db

    async def start(self):
        async with aiosqlite.connect(self.db.db_path) as conn:
            await conn.execute("""CREATE TABLE IF NOT EXISTS standalone_automation_grants (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, definition_id TEXT NOT NULL,
                digest TEXT NOT NULL, principal_json TEXT NOT NULL, audience_json TEXT NOT NULL,
                scopes_json TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")
            await conn.execute("""CREATE TABLE IF NOT EXISTS standalone_manual_automation_grants (
                run_id TEXT PRIMARY KEY, grant_id TEXT NOT NULL)""")
            await conn.commit()

    async def bind_manual_run(self, kind, definition, run_id, context, *, shared=False):
        """Keep a peer request tied to its own approval through a durable handoff."""
        from openagent_server.management_access import MANAGE_AUTOMATION_DEFINITION

        await require_authorized(
            self.service.authorizer, context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind + "/" + definition["id"]),
        )
        async with self._connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                canonical = await self.definition(kind, definition["id"], connection=conn)
            except LookupError as error:
                raise PermissionError("The automation no longer exists") from error
            if definition.get("updated_at") != canonical.get("updated_at"):
                raise PermissionError("The automation changed before this run was accepted")
            digest = definition_digest(kind, canonical)
            grant = await (await conn.execute(
                "SELECT id FROM standalone_automation_grants "
                "WHERE kind=? AND definition_id=? AND digest=? AND principal_json=? AND revoked=0",
                (kind, definition["id"], digest, canonical_json(asdict(context.initiator))),
            )).fetchone()
            if grant is None:
                raise PermissionError("Approve this automation with your own account before running it")
            await self.bind_run(conn, kind, run_id, grant["id"], context.initiator)
            await conn.commit()

    async def bind_run(self, conn, kind, run_id, grant_id, principal):
        """Bind the exact verified grant and result owner before publishing a queue item."""
        await conn.execute(
            "INSERT OR IGNORE INTO standalone_manual_automation_grants VALUES (?, ?)",
            (run_id, grant_id),
        )
        binding = await (await conn.execute(
            "SELECT grant_id FROM standalone_manual_automation_grants WHERE run_id=?", (run_id,),
        )).fetchone()
        if binding["grant_id"] != grant_id:
            raise PermissionError("The run request belongs to a previous approval")
        await self._claim_run_projection(conn, kind, run_id, principal)

    async def authorize_run_projection(self, kind, run_id, context):
        """Keep an occurrence with its original approval and result owner."""
        async with self._connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            binding = await (await conn.execute(
                "SELECT grant_id FROM standalone_manual_automation_grants WHERE run_id=?", (run_id,),
            )).fetchone()
            if binding is not None and binding["grant_id"] != context.delegation_id:
                raise PermissionError("Manual automation authorization changed")
            await self._claim_run_projection(conn, kind, run_id, context.initiator)
            await conn.commit()

    async def run_owner(self, kind, run_id):
        """``(tenant, handle)`` of the user an occurrence ran for, or ``None``.

        Recorded before the work starts, so it outlives the grant of a one-shot
        task. A run approved over the owner's own channel belongs to that
        channel's principal, which nobody signs in as: its owner is the agent's.
        """
        from openagent_server.bridge_vault_access import is_owner_bridge_principal

        async with self._connection() as conn:
            row = await (await conn.execute(
                "SELECT tenant_id, owner_principal_id FROM operational_resource_owners "
                "WHERE resource_type=? AND resource_id=?",
                (_RUN_RESOURCE[kind], run_id),
            )).fetchone()
        principal_kind, _, handle = str(row["owner_principal_id"] if row else "").partition(":")
        if principal_kind != "user" or not handle:
            return None
        if is_owner_bridge_principal(PrincipalRef("openagent", row["tenant_id"], handle, "user")):
            handle = await self.service.directory.owner_handle()
        return (row["tenant_id"], handle) if handle else None

    @staticmethod
    async def _claim_run_projection(conn, kind, run_id, principal):
        from openagent_core.memory.operational.automation import claim_resource

        resource_type = _RUN_RESOURCE[kind]
        owner = f"{principal.kind}:{principal.subject_id}"
        previous = await (await conn.execute(
            "SELECT owner_principal_id FROM operational_resource_owners "
            "WHERE tenant_id=? AND resource_type=? AND resource_id=?",
            (principal.tenant_id, resource_type, run_id),
        )).fetchone()
        if previous is not None:
            if previous["owner_principal_id"] != owner:
                raise PermissionError("Automation result belongs to another principal")
            return
        await claim_resource(
            conn, tenant_id=principal.tenant_id, resource_type=resource_type,
            resource_id=run_id, owner_principal_id=owner,
        )

    @asynccontextmanager
    async def _connection(self, connection=None):
        if connection is not None:
            yield connection
        else:
            async with aiosqlite.connect(self.db.db_path) as opened:
                opened.row_factory = aiosqlite.Row
                yield opened

    async def _goal_definition(self, session_id, *, connection=None):
        """A conversation goal as a delegable definition.

        The digest covers the session and the objective; the status only
        says whether the delegation applies (an active goal).
        """
        async with self._connection(connection) as conn:
            try:
                row = await (
                    await conn.execute(
                        "SELECT objective, status FROM session_goals WHERE session_id=?",
                        (session_id,),
                    )
                ).fetchone()
            except aiosqlite.OperationalError:
                row = None
        if row is None:
            raise LookupError(session_id)
        return {"id": session_id, "objective": row[0], "enabled": row[1] == "active"}

    async def definition(self, kind, identifier, *, connection=None):
        if kind == "goal":
            return await self._goal_definition(identifier, connection=connection)
        table = {
            "task": "scheduled_tasks",
            "event": "events",
            "workflow": "workflow_tasks",
        }.get(kind)
        if table is None:
            raise ValueError("Unknown automation kind")
        async with self._connection(connection) as conn:
            row = await (
                await conn.execute(f"SELECT * FROM {table} WHERE id=?", (identifier,))
            ).fetchone()
            if row is None:
                raise LookupError(identifier)
            return dict(row)

    async def grantable_sources(self, context):
        """Durable capability sources a grant captured by ``context`` would cover.

        Sources leased to a live client connection (desktop or mobile device
        tools) are excluded: a deferred run can never reach them.
        """
        catalog = self.service.runtime.capabilities
        tools = await catalog.discover(context)
        ephemeral = {lease.source_id for lease in context.capabilities}
        return sorted(
            {tool.source_id for tool in tools if tool.source_id not in ephemeral}
        )

    async def granted_sources(self, kind, definition, *, principal=None):
        """Capability sources of the active grant for this exact revision.

        ``None`` when the revision has no active grant.
        """
        digest = definition_digest(kind, definition)
        owner = canonical_json(asdict(principal)) if principal is not None else None
        async with aiosqlite.connect(self.db.db_path) as conn:
            row = await (
                await conn.execute(
                    "SELECT scopes_json FROM standalone_automation_grants "
                    "WHERE kind=? AND definition_id=? AND digest=? AND revoked=0 "
                    "AND (? IS NULL OR principal_json=?)",
                    (kind, definition["id"], digest, owner, owner),
                )
            ).fetchone()
        if row is None:
            return None
        return sorted(
            scope[len("capability:"):]
            for scope in json.loads(row[0])
            if scope.startswith("capability:")
        )

    async def capture(self, kind, definition, context, *, connection=None, sources=None, shared=False):
        from openagent_server.management_access import MANAGE_AUTOMATION_DEFINITION

        await require_authorized(
            self.service.authorizer,
            context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind + "/" + definition["id"]),
        )
        if context.deferred or context.authority != context.initiator:
            raise PermissionError(
                "A new durable grant requires its verified initiating principal"
            )
        current = await self.definition(kind, definition["id"], connection=connection)
        digest = definition_digest(kind, definition)
        if definition_digest(kind, current) != digest:
            raise ValueError(
                "Automation changed while authorization was being captured"
            )
        if not definition.get("enabled", True):
            await self.revoke(kind, definition["id"], context, connection=connection, shared=shared)
            return None
        grantable = set(await self.grantable_sources(context))
        scopes = set(context.scopes)
        if sources is None:
            selected = grantable
        else:
            if not isinstance(sources, (list, tuple)) or not all(isinstance(s, str) and s.strip() for s in sources):
                raise ValueError("sources must be an array of nonempty source IDs")
            selected = set(sources)
            if not selected <= grantable:
                raise PermissionError("Requested sources are not grantable")
            scopes = {scope for scope in scopes if not scope.startswith("capability:")}
        scopes.update("capability:" + source for source in selected)
        identifier = str(uuid.uuid4())
        async with self._connection(connection) as conn:
            if connection is None:
                await conn.execute("BEGIN IMMEDIATE")
            await conn.execute(
                "UPDATE standalone_automation_grants SET revoked=1 WHERE kind=? AND definition_id=?",
                (kind, definition["id"]),
            )
            # Each authorization has a new ID. Reapproving a definition must
            # never reactivate a context carrying the previously revoked grant.
            await conn.execute(
                """INSERT INTO standalone_automation_grants
                (id,kind,definition_id,digest,principal_json,audience_json,scopes_json,revoked)
                VALUES (?,?,?,?,?,?,?,0)""",
                (
                    identifier,
                    kind,
                    definition["id"],
                    digest,
                    canonical_json(asdict(context.initiator)),
                    canonical_json([asdict(p) for p in context.audience]),
                    canonical_json(sorted(scopes)),
                ),
            )
            if connection is None:
                await conn.commit()
        return identifier

    async def revoke(self, kind, identifier, context, *, connection=None, shared=False):
        from openagent_server.management_access import MANAGE_AUTOMATION_DEFINITION

        await require_authorized(
            self.service.authorizer,
            context,
            MANAGE_AUTOMATION_DEFINITION if shared else "automation.manage",
            ResourceRef("automation", context.tenant_id, kind + "/" + identifier),
        )
        async with self._connection(connection) as conn:
            await conn.execute(
                "UPDATE standalone_automation_grants SET revoked=1 WHERE kind=? AND definition_id=?",
                (kind, identifier),
            )
            if connection is None:
                await conn.commit()

    async def _grant(self, identifier):
        async with aiosqlite.connect(self.db.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            row = await (
                await conn.execute(
                    "SELECT * FROM standalone_automation_grants WHERE id=? AND revoked=0",
                    (identifier,),
                )
            ).fetchone()
            return dict(row) if row else None

    async def principal_active(self, principal):
        resolver = getattr(self.service.gateway, "runtime_principal_active", None)
        if resolver is not None:
            return bool(await resolver(principal))
        if principal.authority != "openagent":
            return False
        # Coordinator owns this directory. A member host requires the explicit
        # remote resolver instead of considering a missing local user active.
        async with aiosqlite.connect(self.db.db_path) as conn:
            role = await (
                await conn.execute(
                    "SELECT role,network_id FROM network WHERE singleton=1"
                )
            ).fetchone()
            from openagent_server.bridge_vault_access import (
                bridge_owner_principal_active,
                is_owner_bridge_principal,
            )

            if is_owner_bridge_principal(principal):
                return bool(
                    role is not None
                    and role[1] == principal.tenant_id
                    and bridge_owner_principal_active(
                        principal, self.service.agent.config or {}
                    )
                )
            if (
                role is None
                or role[0] != "coordinator"
                or role[1] != principal.tenant_id
            ):
                return False
            if principal.kind == "user":
                row = await (
                    await conn.execute(
                        "SELECT status FROM network_users WHERE handle=?",
                        (principal.subject_id,),
                    )
                ).fetchone()
                return bool(row and row[0] == "active")
            if principal.kind == "agent":
                row = await (
                    await conn.execute(
                        "SELECT 1 FROM network_agents WHERE handle=?",
                        (principal.subject_id,),
                    )
                ).fetchone()
                return row is not None
        return False

    async def resolve(self, kind, definition, occurrence_id, session_id):
        if not occurrence_id:
            raise ValueError("An existing durable occurrence ID is required")
        digest = definition_digest(kind, definition)
        async with aiosqlite.connect(self.db.db_path) as conn:
            row = await (
                await conn.execute(
                    "SELECT id FROM standalone_automation_grants WHERE kind=? AND definition_id=? AND digest=? AND revoked=0",
                    (kind, definition["id"], digest),
                )
            ).fetchone()
        if row is None:
            raise PermissionError(
                "This automation revision has no active durable authorization"
            )
        grant = await self._grant(row[0])
        principal = PrincipalRef(**json.loads(grant["principal_json"]))
        context = ExecutionContext(
            author=PrincipalRef(
                "openagent", principal.tenant_id, self.service.agent.name, "agent"
            ),
            initiator=principal,
            authority=principal,
            session_id=session_id,
            agent_id=self.service.agent.name,
            audience=tuple(
                PrincipalRef(**p) for p in json.loads(grant["audience_json"])
            ),
            scopes=tuple(json.loads(grant["scopes_json"])),
            delegation_id=grant["id"],
            deferred=True,
        )
        if not await self.validate(context):
            raise PermissionError("Automation authority changed")
        return context

    async def validate(self, context):
        if not context.delegation_id or context.capabilities or context.ingress_id:
            return False
        grant = await self._grant(context.delegation_id)
        if grant is None:
            return False
        principal = PrincipalRef(**json.loads(grant["principal_json"]))
        if context.authority != principal or context.initiator != principal:
            return False
        if context.audience != tuple(
            PrincipalRef(**p) for p in json.loads(grant["audience_json"])
        ):
            return False
        try:
            current = await self.definition(grant["kind"], grant["definition_id"])
        except LookupError:
            return False
        granted = set(json.loads(grant["scopes_json"]))
        requested = set(context.scopes)
        if not requested.issubset(granted):
            from openagent_core.core.builtin_tasks import DREAM_MODE_TASK_NAME
            from openagent_core.memory.vault.document_dream import DreamClaim
            from openagent_server.document_vault import SPACE
            run_id = context.session_id.removeprefix("dream-session-")
            claim = DreamClaim(context.tenant_id, context.agent_id, SPACE, 0, run_id, "")
            if (grant["kind"] != "task" or current.get("name") != DREAM_MODE_TASK_NAME
                    or context.session_id != claim.session_id or context.agent_id != self.service.agent.name
                    or "capability:vault" not in granted or requested != {"capability:vault",claim.context_scope}
                    or not isinstance(run_id,str) or len(run_id) != 32
                    or any(c not in "0123456789abcdef" for c in run_id)):
                return False
        enabled_for_occurrence = bool(current.get("enabled", True))
        if not enabled_for_occurrence:
            enabled_for_occurrence = await self._claimed_one_shot_is_active(
                grant, current, context,
            )
        return (
            enabled_for_occurrence
            and definition_digest(grant["kind"], current) == grant["digest"]
            and await self.principal_active(principal)
        )

    async def _claimed_one_shot_is_active(self, grant, definition, context):
        """Keep one atomically claimed one-shot authorized until it finishes.

        The scheduler disables a one-shot in the same transaction that opens
        its durable ``task_runs`` row. That prevents a second tick or manual
        request from launching it again, but the already-admitted occurrence
        must remain valid while its row is ``running``. No other disabled
        definition receives this exception.
        """
        if grant["kind"] != "task":
            return False
        from openagent_core.memory.schedule import is_one_shot_expression

        if not is_one_shot_expression(definition.get("cron_expression")):
            return False
        prefix = f"automation:task:{definition['id']}:"
        occurrence_id = await self._claimed_occurrence_id(
            grant, context, prefix,
        )
        if not occurrence_id:
            return False
        async with aiosqlite.connect(self.db.db_path) as conn:
            row = await (
                await conn.execute(
                    "SELECT status,finished_at FROM task_runs WHERE id=? AND task_id=? "
                    "AND trigger='schedule'",
                    (occurrence_id, definition["id"]),
                )
            ).fetchone()
        if row is None:
            return False
        if row[0] == "running":
            return True
        # The task projection becomes terminal inside the host operation,
        # immediately before the outer durable Runtime publishes and observes
        # its own terminal record. Keep that tiny hand-off valid, but never
        # turn a completed one-shot into a permanently reusable delegation.
        finished_at = row[1]
        return bool(finished_at and float(finished_at) >= time.time() - 300)

    async def _claimed_occurrence_id(self, grant, context, prefix):
        """Resolve a claimed occurrence through its durable Runtime ancestry.

        The outer automation operation uses an ``automation:task:...``
        session, but a real scheduled firing immediately spawns a durable
        child chat.  ``ExecutionContext.child`` intentionally gives that run
        the child session id while retaining the exact delegation and records
        the outer run as ``parent_run_id``.  Requiring the prefix on every
        descendant therefore rejected the real child after the scheduler had
        atomically disabled the one-shot definition.

        Walk only persisted, same-delegation parent requests.  This does not
        trust a caller-supplied session name and it lets nested sub-agents
        finish without making any other disabled definition executable.
        """
        if context.session_id.startswith(prefix):
            return context.session_id[len(prefix):]
        parent_run_id = context.parent_run_id
        if not parent_run_id:
            return None
        runtime = getattr(self.service, "runtime", None)
        services = getattr(runtime, "services", None)
        store = getattr(services, "store", None)
        accepted_request = getattr(store, "accepted_request", None)
        if not callable(accepted_request):
            return None
        seen = set()
        for _ in range(32):
            if not parent_run_id or parent_run_id in seen:
                return None
            seen.add(parent_run_id)
            try:
                accepted = await accepted_request(parent_run_id)
            except (LookupError, ValueError):
                return None
            if (
                accepted.delegation_id != grant["id"]
                or accepted.authority != context.authority
                or accepted.initiator != context.initiator
                or tuple(accepted.audience) != context.audience
                or not set(context.scopes).issubset(accepted.scopes)
            ):
                return None
            session_id = accepted.request.session_id
            if session_id.startswith(prefix):
                return session_id[len(prefix):]
            parent_run_id = accepted.parent_run_id
        return None

    async def complete_occurrence(self, context):
        """Retire a one-shot delegation after its accepted occurrence ends."""
        if not context.delegation_id:
            return
        async with aiosqlite.connect(self.db.db_path) as conn:
            await conn.execute(
                "UPDATE standalone_automation_grants SET revoked=1 WHERE id=?",
                (context.delegation_id,),
            )
            await conn.commit()

    def identity(self, context):
        principal = context.authority
        return OnBehalfIdentity(
            principal.tenant_id,
            principal.kind,
            principal.subject_id,
            "delegation:" + context.delegation_id,
            "delegation",
        )

    @asynccontextmanager
    async def execution_scope(self, context):
        if not await self.validate(context):
            raise PermissionError("Automation delegation is revoked")
        token = install_on_behalf_identity(self.identity(context))
        try:
            yield
        finally:
            reset_on_behalf_identity(token)
