"""Standalone gateway adapter over the single public runtime run service."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
import uuid
import os

from aiohttp import web

from openagent_core import Runtime, RuntimeServices, RuntimeSettings
from openagent_core.contracts import (
    AdmissionCapacityExceeded,
    IdempotencyConflict,
    ResourceRef,
    RunRequest,
)
from openagent_core.engine import AgentExecutor, AgentModelCatalog
from openagent_core.core.on_behalf_context import current_on_behalf_identity
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server.runtime_access import NativeRuntimeAuthorizer


_RUN_OBSERVER_MIN_POLL_SECONDS = 0.025
_RUN_OBSERVER_MAX_POLL_SECONDS = 0.25


@dataclass(slots=True)
class PreparedRun:
    request: Any
    context: Any
    cancel_on_detach: bool = True
    on_child: Any = None


async def _mirror_runtime_child(service, context, parent_run, child_run, child_session, emit):
    """Observe an admitted child without constructing or cancelling execution."""
    from types import SimpleNamespace
    record = await service.runtime.get_run(child_run, context)
    if record.parent_run_id != parent_run or record.session_id != child_session:
        raise PermissionError("Child stream does not belong to the observed parent")

    async def status(text):
        await emit({"kind": "status", "session_id": child_session, "text": text})

    reason = "error"
    try:
        child = PreparedRun(SimpleNamespace(run_id=child_run), context, cancel_on_detach=False)
        async for frame in service.observe_run(child, on_status=status):
            if frame.get("kind") == "delta":
                await emit({"kind": "delta", "session_id": child_session, "text": frame.get("text") or ""})
        reason = "completed"
    except asyncio.CancelledError:
        raise
    except Exception:
        # Failure/revocation is public state, never the provider diagnostics.
        try:
            record = await service.runtime.get_run(child_run, context)
            if record.status in {"cancelled", "interrupted"}:
                reason = "cancelled"
        except Exception:
            pass
    await emit({"kind": "turn_complete", "session_id": child_session, "reason": reason})


class RuntimeAgentFacade:
    """Retain transport properties while all reasoning uses public admission."""

    def __init__(self, service: NativeRuntimeService, agent: Any):
        object.__setattr__(self, "_service", service)
        object.__setattr__(self, "_agent", agent)

    def __getattr__(self, name: str):
        return getattr(self._agent, name)

    def __setattr__(self, name: str, value: Any):
        setattr(self._agent, name, value)

    def canonical_access_context(self, principal):
        from openagent_identity.runtime_access import AccessContext

        return AccessContext.from_on_behalf_identity(principal)

    async def run_stream(
        self,
        message: str,
        user_id: str = "",
        session_id: str | None = None,
        attachments: list[dict] | None = None,
        on_status: Any = None,
        model_override: Any = None,
        author: dict | None = None,
        run_id: str | None = None,
        steer_run_id: str | None = None,
    ):
        if not session_id:
            raise ValueError("A durable runtime session ID is required")
        prepared = self._service.prepared_runs.get(run_id) if run_id else None
        if prepared is not None:
            identity = current_on_behalf_identity()
            from openagent_core.contracts import PrincipalRef

            if identity is None or prepared.context.initiator != PrincipalRef(
                "openagent",
                identity.tenant_id,
                identity.handle,
                identity.principal_type,
            ):
                raise PermissionError(
                    "Prepared run does not match this authenticated turn"
                )
            if (
                prepared.request.session_id != session_id
                or prepared.request.input != message
                or tuple(prepared.request.attachments) != tuple(attachments or ())
            ):
                raise IdempotencyConflict(
                    "Prepared run input differs from the accepted request"
                )
            from openagent_core.runtime import execution_scope
            with execution_scope(self._service.runtime, prepared.context, prepared.request.run_id):
                async for event in self._service.observe_run(prepared, on_status=on_status):
                    yield event
            return
        from openagent_core.runtime import current_runtime, current_execution_context

        active = (
            current_execution_context()
            if current_runtime() is self._service.runtime
            else None
        )
        if active is not None:
            context = active
        else:
            identity = current_on_behalf_identity()
            if identity is None:
                raise PermissionError(
                    "Agent execution requires verified ingress or an explicit delegation"
                )
        model_ref = None
        if model_override is not None:
            model_ref = getattr(model_override, "runtime_id", None)
            if not model_ref:
                raise ValueError("Model overrides require a registered model reference")
        identifier = run_id or str(uuid.uuid4())
        request = RunRequest(
            identifier,
            session_id,
            identifier,
            message,
            attachments=tuple(attachments or ()),
            model_ref=model_ref,
            steer_run_id=steer_run_id,
        )
        if active is not None:
            await self._service.runtime.spawn(
                request, context, deferred=context.deferred
            )
            self._service.prepared_runs.setdefault(
                identifier, PreparedRun(request, context)
            )
        else:
            from openagent_core.core.execution_origin import (
                current_execution_origin,
                current_ingress_identity,
            )

            await self._service.admit_message(
                identity=identity,
                message=message,
                session_id=session_id,
                run_id=identifier,
                attachments=attachments or (),
                model_ref=model_ref,
                steer_run_id=steer_run_id,
                origin=current_execution_origin(),
                ingress=current_ingress_identity(),
            )
        from openagent_core.runtime import execution_scope
        prepared = self._service.prepared_runs[identifier]
        with execution_scope(self._service.runtime, prepared.context, identifier):
            async for event in self._service.observe_run(prepared, on_status=on_status):
                yield event

    async def run(self, message: str, **kwargs):
        parts = []
        final = None
        async for event in self.run_stream(message, **kwargs):
            if event.get("kind") == "delta":
                parts.append(event.get("text") or "")
            elif event.get("kind") == "done":
                final = event.get("text") or ""
        return final if final is not None else "".join(parts)


class NativeRuntimeService:
    def __init__(self, gateway: Any, agent: Any):
        self.gateway = gateway
        self.agent = agent
        self.project_tasks = None
        from openagent_server.runtime_directory import NativeRuntimeDirectory

        self.directory = NativeRuntimeDirectory(gateway, agent)
        if not getattr(gateway, "runtime_audience_resolver", None):
            gateway.runtime_audience_resolver = self.directory.audience
        if not getattr(gateway, "runtime_principal_active", None):
            gateway.runtime_principal_active = self.directory.principal_active
        self._interactive_sources: dict[str, tuple[Any, Any]] = {}
        self._interactive_leases: dict[str, tuple] = {}
        self._interactive_origins: dict[str, tuple] = {}
        # Exact origins whose transport dropped while turns held their leases,
        # mapped to the timer that revokes them if the origin does not return.
        self._detached_origins: dict[tuple, asyncio.TimerHandle] = {}
        self.authorizer = NativeRuntimeAuthorizer(
            gateway,
            agent.memory_db.db_path,
            source_authorizer=getattr(gateway, "runtime_source_authorizer", None)
            or self._authorize_source,
        )
        self.capability_context_resolver = (
            getattr(gateway, "runtime_capability_context_resolver", None)
            or self._capability_context
        )
        from openagent_server.catalog_service import NativeCatalogService

        self.catalog_management = NativeCatalogService(agent, self.authorizer)
        from openagent_server.management_access import ManagementAccess

        self.management_access = ManagementAccess(self)
        from openagent_server.official_connectors import OfficialConnectors
        self.official_connectors = OfficialConnectors(self)
        self.store = SqliteRuntimeStore(agent.memory_db.db_path)
        self.document_vault = None
        from openagent_server.automation_device_consent import AutomationDeviceConsents

        self.device_consents = AutomationDeviceConsents(agent.memory_db.db_path)
        # Devices lent to their owner's automations: namespace -> loan, and
        # each lent source id -> its namespace.
        self._lent_devices: dict[str, dict] = {}
        self._lent_sources: dict[str, str] = {}
        self.runtime = None
        self.owner_learning = None
        self.prepared_runs: dict[str, PreparedRun] = {}
        self.dashboards = None
        self.code_executor = None
        from openagent_server.automation_authority import NativeAutomationAuthority

        self.automations = NativeAutomationAuthority(self)
        self.authorizer.delegations = self.automations
        from openagent_server.automation_management import NativeAutomationManagement

        self.automation_management = NativeAutomationManagement(self)
        from openagent_server.notices import NativeNotices

        self.notices = NativeNotices(agent.memory_db.db_path)
        from openagent_server.automation_execution import NativeAutomationExecution

        self.automation_execution = NativeAutomationExecution(self)
        from openagent_server.memory_access import NativeMemoryAccess

        self.memory_access = NativeMemoryAccess(self)
        self.authorizer.memory_authorizer = self.memory_access.authorize
        self.facade = RuntimeAgentFacade(self, agent)
        from openagent_core.automation_runtime import AutomationRuntime

        self.automation_runtime = AutomationRuntime(
            self.agent.memory_db, self.facade, self.automation_execution,
        )

    async def admit_message(
        self,
        *,
        identity,
        message,
        session_id,
        run_id,
        attachments=(),
        origin=None,
        ingress=None,
        steer_run_id=None,
        model_ref=None,
    ):
        from dataclasses import replace
        from openagent_core.core.execution_origin import (
            execution_origin_scope,
            ingress_identity_scope,
        )
        from openagent_core.core.on_behalf_context import (
            install_on_behalf_identity,
            reset_on_behalf_identity,
        )
        from openagent_core.contracts import PrincipalRef

        principal = PrincipalRef(
            "openagent", identity.tenant_id, identity.handle, identity.principal_type
        )
        token = install_on_behalf_identity(identity)
        try:
            with execution_origin_scope(origin), ingress_identity_scope(ingress):
                context = await self.authorizer.context_for_identity(
                    identity, session_id
                )
                try:
                    accepted = await self.runtime.accepted_request(run_id, context)
                except LookupError:
                    accepted = None
                if accepted is not None:
                    request = accepted.request
                    if (
                        accepted.initiator != principal
                        or accepted.author != principal
                        or request.session_id != session_id
                        or request.input != message
                        or tuple(request.attachments) != tuple(attachments)
                        or request.model_ref != model_ref
                    ):
                        raise IdempotencyConflict(
                            "Request differs from its durable acceptance"
                        )
                    # Observation uses current authorization. Original capability
                    # leases and steering target never become a new execution.
                    prepared = PreparedRun(request, context, cancel_on_detach=False)
                    self.prepared_runs[run_id] = prepared
                    return prepared
                context = replace(
                    context,
                    capabilities=tuple(await self.capability_context_resolver(context)),
                )
                request = RunRequest(
                    run_id,
                    session_id,
                    run_id,
                    message,
                    attachments=tuple(attachments),
                    model_ref=model_ref,
                    steer_run_id=steer_run_id,
                )
                await self.runtime.submit(request, context)
        finally:
            reset_on_behalf_identity(token)
        prepared = PreparedRun(request, context)
        self.prepared_runs[run_id] = prepared
        return prepared

    async def observe_run(self, prepared, *, on_status=None):
        identifier = prepared.request.run_id
        context = prepared.context
        cursor = 0
        completed_frame = False
        terminal_seen = False
        poll_delay = _RUN_OBSERVER_MIN_POLL_SECONDS
        from openagent_server.procedure_learning import Evidence
        evidence = Evidence()
        tool_statuses = {}
        provider_calls = {}
        catalog_calls = {}
        child_links = {}
        child_observers = set()
        from openagent_core.stream.child_stream import current_child_stream_emitter
        child_emitter = current_child_stream_emitter()
        import json

        async def status_update(tool, *, provider_id=None):
            call_id = tool.get("tool_call_id")
            if not call_id:
                await on_status(json.dumps(tool))
                return
            provider_id = provider_id or call_id
            if call_id != provider_id:
                provider_calls[provider_id] = call_id
            previous = tool_statuses.get(call_id, {})
            child = child_links.get(provider_id)
            tool = {**previous, **tool}
            if child:
                tool["child_session_id"], tool["child_run_id"] = child
            tool_statuses[call_id] = tool
            await on_status(json.dumps(tool))

        try:
            while True:
                page = await self.runtime.events_page(identifier, cursor, context, limit=128)
                cursor = page.cursor
                for event in page.events:
                    if event.kind == "tool.completed":
                        if getattr(event, "run_id", None) == identifier:
                            evidence.add(event.payload)
                        else:
                            evidence.invalid = True
                    if event.kind == "run.stream":
                        payload = dict(event.payload)
                        if payload.get("kind") == "done" and child_observers:
                            # Flush already terminal child observers before
                            # the channel finishes its parent message.
                            await asyncio.wait(child_observers, timeout=.25)
                        completed_frame = (
                            completed_frame or payload.get("kind") == "done"
                        )
                        yield payload
                    elif event.kind == "run.child":
                        child_id = event.payload.get("child_session_id")
                        child_run = event.payload.get("child_run_id")
                        provider_id = event.payload.get("provider_tool_call_id")
                        if not all(isinstance(value, str) and value for value in (child_id, child_run)):
                            continue
                        if prepared.on_child is not None:
                            prepared.on_child(identifier, child_id, child_run)
                        if on_status is not None and isinstance(provider_id, str) and provider_id:
                            # Parallel children must never bind by timing or
                            # by tool name. A catalog call may use its own ID.
                            child_links[provider_id] = (child_id, child_run)
                            current = tool_statuses.get(provider_calls.get(provider_id, provider_id))
                            await status_update(current or {
                                "tool_call_id": provider_id, "tool_name": "delegate_task_to_member",
                            }, provider_id=provider_id)
                        if prepared.on_child is None and child_emitter is not None:
                            observer = asyncio.create_task(_mirror_runtime_child(
                                self, context, identifier, child_run, child_id, child_emitter))
                            child_observers.add(observer)
                    elif event.kind == "run.status" and on_status is not None:
                        text = str(event.payload.get("text") or "")
                        try:
                            status = json.loads(text)
                        except (ValueError, TypeError):
                            status = None
                        if isinstance(status, dict):
                            # The catalog reports what ran, and with the real arguments.
                            name = str(status.get("tool_name"))
                            if (name not in ("tool_search_call_tool", "tool_search_call_named_tool")
                                    and catalog_calls.get(status.get("tool_call_id")) != name.rpartition("/")[2]):
                                await status_update(status)
                        else:
                            await on_status(text)
                    elif event.kind in {"tool.invoking", "tool.completed"} and on_status is not None:
                        call_id = event.payload["call_id"]
                        binding = event.payload["binding"]
                        # A model can call this tool by its own name. Its card is then already there.
                        provider_id = binding.get("provider_call_id")
                        shown = tool_statuses.get(provider_id)
                        if provider_id:
                            catalog_calls[provider_id] = binding["name"]
                        if shown and str(shown.get("tool_name")).rpartition("/")[2] == binding["name"]:
                            call_id = provider_id
                        status = {
                            **tool_statuses.get(call_id, {}),
                            "tool_call_id": call_id,
                            "tool_name": binding["name"],
                            "tool_server": binding["source_id"],
                            "tool_ref": binding["tool_ref"],
                            "metadata": binding.get("metadata", {}),
                            "tool_args": event.payload["arguments"],
                            "execution_host": binding.get("execution_host"),
                            "result": None,
                        }
                        if event.kind == "tool.completed":
                            status = {**status, "result": json.dumps(
                                event.payload.get("result", event.payload.get("error"))),
                                "tool_call_error": event.payload.get("status") != "success"}
                        await status_update(status, provider_id=binding.get("provider_call_id"))
                if page.has_more:
                    continue
                if page.events:
                    poll_delay = _RUN_OBSERVER_MIN_POLL_SECONDS
                poll = getattr(self.runtime, "poll_run", None)
                record = (await poll(identifier, context, poll_delay) if poll is not None
                          else await self.runtime.get_run(identifier, context))
                if record is not None and record.terminal:
                    if not terminal_seen and not completed_frame:
                        # The final event can land between reading the page
                        # and reading the terminal record. Drain it once more
                        # so progress or final attachments are not discarded.
                        terminal_seen = True
                        continue
                    learning = getattr(self, "owner_learning", None)
                    if learning is not None:
                        await learning.observe(prepared.request, context, record, evidence)
                    if record.status != "success":
                        from openagent_server.public_run_errors import public_run_error
                        raise public_run_error(record)
                    if not completed_frame:
                        yield {
                            "kind": "done",
                            "text": record.output or "",
                            "run_id": identifier,
                        }
                    return
                if poll is None:
                    await asyncio.sleep(poll_delay)
                poll_delay = min(poll_delay * 2, _RUN_OBSERVER_MAX_POLL_SECONDS)
        except asyncio.CancelledError:
            # StreamSession cancels its consumer for an explicit stop/barge-in;
            # websocket detach does not close the server-owned StreamSession.
            if prepared.cancel_on_detach:
                await asyncio.shield(self.runtime.cancel(identifier, context))
            raise
        finally:
            for observer in child_observers:
                if not observer.done():
                    observer.cancel()
            if child_observers:
                await asyncio.gather(*child_observers, return_exceptions=True)

    async def start(self):
        from dataclasses import replace
        from openagent_core.capabilities import CapabilityCatalog
        from openagent_core import ServiceRegistry
        from openagent_core import DelegationService, ModelCatalog
        from openagent_core.code_execution import CodeExecutor
        from openagent_core.memory_access import MemoryAccess
        await self.catalog_management.start()
        await self.management_access.start()
        await self.official_connectors.start()
        await self.automations.start()
        await self.notices.start()
        self.project_tasks = None
        if self.agent.config.get("project_tasks"):
            from openagent_server.project_tasks import StandaloneProjectTasks

            self.project_tasks = await StandaloneProjectTasks.from_service(self)
        self.authorizer.project_task_access = self.project_tasks.session_access if self.project_tasks else None
        approvals = getattr(self.gateway, "approved_operations", None)
        options = approvals.executor_options() if approvals is not None else {}
        if self.project_tasks:
            options["request_scope"] = self.project_tasks.request_scope
        executor = AgentExecutor(self.agent, owns_agent=False, **options)
        environment = dict(getattr(self.agent, "product_environment", os.environ))
        from openagent_server.code_execution import build_code_executor

        self.code_executor = build_code_executor(self.agent.config, environment)
        from openagent_core.mcp.pool import MCPPool
        from openagent_server.bootstrap import standalone_spec_resolver
        from openagent_product_config import build_module_catalog, standalone_profile

        async def mcp_pool_factory(_module_context):
            pool = await MCPPool.from_db(
                self.agent.memory_db,
                db_path=self.agent.memory_db.db_path,
                host_spec_resolver=standalone_spec_resolver(
                    self.agent.config, environment=environment
                ),
            )
            pool.bind_agent_runtime(self.agent)
            # Host opt-in and canonical row ownership are resolved through the
            # same public resolver as ordinary tool calls, never from viewer data.
            resolver = standalone_spec_resolver(self.agent.config, environment=environment)
            for row in await self.agent.memory_db.list_mcps():
                if row.get("name") != "computer-control" or not row.get("enabled", True):
                    continue
                spec = resolver(row, self.agent.memory_db.db_path)
                if spec and spec.get("command"):
                    from openagent_device_tools.media import NativeDesktopMedia
                    media = NativeDesktopMedia(spec["command"], environment=spec.get("env"), cwd=spec.get("_cwd"))
                    if await media.qualify():
                        pool.register_media_executor("computer-control", media)
            return pool

        memory_config = self.agent.config.get("memory") or {}
        vault_path = Path(
            memory_config.get("vault_path")
            or Path(self.agent.memory_db.db_path).resolve().parent / "memories"
        )
        from openagent_server.document_vault import create_document_vault, uses_documents
        document_backend = uses_documents(self.agent.config)
        profile = standalone_profile(
            generation=max(1, int(self.agent.config.get("_runtime_profile_generation", 1))),
            db_path=self.agent.memory_db.db_path,
            vault_path=vault_path,
            document_vault=document_backend,
            environment=environment,
            mcp_pool_factory=mcp_pool_factory,
            agent_name=self.agent.name,
            automation_runtime=self.automation_runtime,
            ptc_enabled=bool((self.agent.config.get("ptc") or {}).get("enabled")),
            local_e2e=self.agent.config.get("_local_e2e") is True,
        )
        model_catalog = AgentModelCatalog(self.agent, self.authorizer)
        registry = ServiceRegistry({
            "module.reference_inspector": self.automation_management,
            ModelCatalog: model_catalog,
            "models": model_catalog,
            DelegationService: self.automations,
            "delegations": self.automations,
            "catalog_management": self.catalog_management,
            "automation_management": self.automation_management,
            "user_sources": self.catalog_management.user_sources,
            MemoryAccess: self.memory_access,
            "memory_access": self.memory_access,
        })
        if document_backend and "vault" in profile.module_ids:
            from openagent_core.memory_access import InheritedDocumentHistory
            from openagent_core.memory.vault.documents import SqlDocumentVault
            self.document_vault = await create_document_vault(self)
            registry.bind(SqlDocumentVault, self.document_vault)
            registry.bind(InheritedDocumentHistory, self)
            from openagent_core.dream_evidence import DocumentDreamEvidence
            from openagent_server.document_vault import create_dream_evidence
            registry.bind(DocumentDreamEvidence, await create_dream_evidence(self,self.document_vault))
        from openagent_server.attachment_publisher import build_attachment_publisher
        attachment_publisher = build_attachment_publisher(self)
        registry.bind("attachments.publisher", attachment_publisher)
        if document_backend and "vault" in profile.module_ids and attachment_publisher.reader is not None:
            from openagent_core.artifacts import DocumentAttachmentSink
            from openagent_core.document_attachments import read_staged_document_file
            registry.bind(DocumentAttachmentSink, DocumentAttachmentSink(
                repository=attachment_publisher.artifacts,
                read_file=read_staged_document_file,
                authorize=attachment_publisher.authorize_document_output,
            ))
        if self.code_executor is not None:
            registry.bind(CodeExecutor, self.code_executor)
            registry.bind("code_executor", self.code_executor)
        self.runtime = Runtime(
            RuntimeSettings(
                self.agent.name,
                Path(self.agent.memory_db.db_path).resolve().parent,
                environment=tuple(sorted(environment.items())),
                child_concurrency=max(
                    1, int(environment.get("OPENAGENT_CHILD_SESSION_CONCURRENCY", "16"))
                ),
                child_max_depth=max(
                    1, int(environment.get("OPENAGENT_CHILD_SESSION_MAX_DEPTH", "1"))
                ),
                child_chain_concurrency=max(
                    1,
                    int(
                        environment.get(
                            "OPENAGENT_CHILD_SESSION_PER_CHAIN",
                            environment.get("OPENAGENT_CHILD_SESSION_PER_PARENT", "8"),
                        )
                    ),
                ),
            ),
            RuntimeServices(
                self.store,
                executor,
                self.authorizer,
                capabilities=CapabilityCatalog(self.authorizer, allow_dynamic=True),
                registry=registry,
            ),
            modules=(executor,),
            profile=profile,
            module_catalog=build_module_catalog(),
        )
        from openagent_server.connector_attachments import register_connector_attachments

        register_connector_attachments(
            self.runtime, self.agent.memory_db, attachment_publisher, environment,
        )
        if hasattr(self.agent, "extensions"):
            from openagent_server.dashboard_capabilities import DashboardCapabilities

            self.dashboards = DashboardCapabilities(self.gateway, self.agent)
            self.agent.extensions = replace(
                self.agent.extensions,
                content_validator=self.dashboards.content_validator,
            )
            # Preserve the exact qualified extension set for sealed connectors.
            if (not self.official_connectors.privacy_enabled()
                    and environment.get("OPENAGENT_OWNER_REPORT_LEARNING") != "1"
                    and self.agent.config.get("personal_learning", True) is True):
                document = self.agent.extensions.procedure_document
                if document is None and self.document_vault is not None:
                    document = self.document_vault.procedure_document
                self.agent.extensions = replace(
                    self.agent.extensions, acknowledge_procedure_edits=True, procedure_document=document,
                    **({"personal_workroom": self.agent.config.get("personal_workroom", True) is True}
                       if hasattr(self.agent.extensions, "personal_workroom") else {}),
                )
            from openagent_product_config.prompts import ProductPromptProvider

            self.agent.host_prompt_provider = ProductPromptProvider(
                self._dashboard_prompt_available, include_defaults=False
            )
        from openagent_core.runtime import runtime_scope
        from openagent_core.core.hooks import set_quick_commands, set_hooks

        with runtime_scope(self.runtime):
            set_quick_commands(self.agent.config.get("quick_commands") or {})
            set_hooks(self.agent.config.get("hooks") or {})
        if self.official_connectors.privacy_enabled():
            # Install canonical sinks before recovery, modules or sources run.
            # Runtime.start retains ownership and its idempotent store startup.
            await self.store.start()
            from openagent_server.connector_privacy import install_local_privacy, qualify_local_coverage

            install_local_privacy(self.official_connectors, self.runtime)
            self.official_connectors.privacy_processor.covered_surfaces = await qualify_local_coverage(
                self.official_connectors, self.runtime, dashboards=self.dashboards)
        if environment.get("OPENAGENT_OWNER_REPORT_LEARNING") == "1":
            from openagent_server.owner_learning import configured_learning

            if executor.request_scope is not None:
                raise ValueError("Owner reports require a dedicated request scope")
            self.owner_learning = configured_learning(
                self.agent, self.directory, self.authorizer, environment)
            executor.request_scope = self.owner_learning.request_scope
            from openagent_server import task_learning

            await task_learning.refresh(self.owner_learning)
        await self.runtime.start()
        await self.official_connectors.attach_sources()
        mcp_service = self.runtime.service("mcp.service")
        if mcp_service is not None and mcp_service.pool is not None:
            mcp_service.pool.bind_gateway_runtime(self.gateway)

    def _dashboard_prompt_available(self, context):
        from openagent_core.contracts import ResourceRef

        if context is None or self.dashboards is None:
            return False
        return any(
            self.dashboards.authorize_source(
                context,
                "tool.discover",
                ResourceRef("capability", context.tenant_id, lease.source_id),
                audience=context.audience,
            )
            is True
            for lease in context.capabilities
        )

    async def close(self):
        try:
            if self.project_tasks is not None:
                await self.project_tasks.close()
            if getattr(self, "mcp_apps", None) is not None:
                await self.mcp_apps.shutdown()
                if self.runtime is not None:
                    self.runtime.services.registry.unbind("mcp_apps", owner="host")
                self.mcp_apps = None
            await self.official_connectors.close()
            try:
                if self.runtime is not None:
                    await self.runtime.close()
            finally:
                if self.owner_learning is not None:
                    self.owner_learning.close()
                    self.owner_learning = None
                if getattr(self, "document_vault", None) is not None:
                    await self.document_vault.engine.dispose()
                    self.document_vault = None
                if self.code_executor is not None:
                    await self.code_executor.close()
        finally:
            # Last, so that every other part can still be authorized while it
            # closes, and whatever failed above.
            await self.close_policy_connection()

    async def close_policy_connection(self):
        """End the authorizer's database connection before the database owner shuts down.

        See _PolicyReader.close. Every later check is refused.
        """
        authorizer = getattr(self, "authorizer", None)
        if isinstance(authorizer, NativeRuntimeAuthorizer):
            await authorizer.close()

    def revoke_connection(self, connection_id):
        if self.dashboards is not None:
            self.dashboards.revoke_connection(self.runtime.capabilities, connection_id)

    @staticmethod
    def _origin_key(origin) -> tuple:
        return (origin.device_id, origin.client_instance_id,
                origin.generation, origin.auth_epoch)

    def revoke_device_origin(self, origin):
        """Revoke an exact origin's interactive leases now."""
        self._revoke_origin_key(self._origin_key(origin))

    def _revoke_origin_key(self, origin_key) -> None:
        from openagent_core.mcp.catalog import revoke_interactive_capabilities

        timer = self._detached_origins.pop(origin_key, None)
        if timer is not None:
            timer.cancel()
        for namespace in tuple(self._interactive_leases):
            if self._interactive_origins.get(namespace) == origin_key:
                self._interactive_origins.pop(namespace, None)
                leases = self._interactive_leases.pop(namespace)
                revoke_interactive_capabilities(self.runtime.capabilities, leases)
                for lease in leases:
                    self._interactive_sources.pop(lease.source_id, None)
        self._end_loans(lambda loan: loan["origin_key"] == origin_key)

    def detach_device_origin(self, origin, *, grace_s: float) -> None:
        """Keep an exact origin's leases while only its transport is down.

        A running turn's capability catalog is frozen at admission, so a
        lease revoked here could never come back to that turn. The registry
        retains tool definitions for that origin and admits safe calls after
        the same device, instance, generation and authorization reconnect.
        The registered leases stay scoped to their existing turn. Without
        that return within ``grace_s`` the leases are revoked.
        """
        origin_key = self._origin_key(origin)
        self._end_loans(lambda loan: loan["origin_key"] == origin_key)
        if (origin_key in self._detached_origins
                or origin_key not in self._interactive_origins.values()):
            return
        loop = asyncio.get_running_loop()
        self._detached_origins[origin_key] = loop.call_later(
            max(0.0, float(grace_s)), self._revoke_origin_key, origin_key)

    def reattach_device_origin(self, origin) -> None:
        """The exact origin registered again; older origins of it end.

        Leases held for this same origin stay valid for running turns. Any
        other generation or authorization epoch of the same client instance
        can never register again, so its leases are revoked immediately.
        """
        origin_key = self._origin_key(origin)
        timer = self._detached_origins.pop(origin_key, None)
        if timer is not None:
            timer.cancel()
        superseded = {key for key in (*self._interactive_origins.values(), *self._detached_origins)
                      if key[:2] == origin_key[:2] and key != origin_key}
        for key in superseded:
            self._revoke_origin_key(key)

    def revoke_device_origins(self, device_id: str, below_epoch: int) -> None:
        """Revoke every origin of a device authorized before ``below_epoch``."""
        ended = {key for key in (*self._interactive_origins.values(), *self._detached_origins)
                 if key[0] == device_id and key[3] < below_epoch}
        for key in ended:
            self._revoke_origin_key(key)

    async def context(self, request: Any, session_id: str):
        identity = await self.authorizer.bind_request(request)
        return await self.authorizer.context_for_identity(identity, session_id)

    async def _device_owner(self, context):
        """Resolve a currently authorized private interactive device owner."""
        from openagent_core.contracts import PrincipalRef
        from openagent_server.bridge_vault_access import bridge_device_owner, is_owner_bridge_principal

        if (context.deferred or not context.ingress_id or context.author != context.initiator
                or context.authority != context.initiator or context.initiator.kind != "user"
                or context.audience != (context.initiator,)):
            return None
        if str(context.ingress_id).startswith("channel:"):
            binding = await self.authorizer._channel(context)
            if binding is None:
                return None
        else:
            binding = await self.authorizer._binding(context)
            if binding is None or binding.identity.auth_kind != "device_cert":
                return None
        principal = context.initiator
        if is_owner_bridge_principal(principal):
            handle = bridge_device_owner(context, self.agent.config)
            if handle is None:
                return None
            principal = PrincipalRef("openagent", context.tenant_id, handle, "user")
            return principal if await self.directory.principal_active(principal) else None
        # Native middleware and mapped-channel callbacks already revalidate the
        # exact user's current directory/certificate. Do not require a separate
        # coordinator from valid single-installation native ingress.
        return principal

    async def _private_run_route(self, context, granted, *, inherited_sources=frozenset()):
        if context.deferred:
            return False
        if context.session_id == granted.session_id:
            return True
        if context.author.kind != "agent" or not context.parent_run_id:
            return False
        parent_id, seen = context.parent_run_id, set()
        while parent_id is not None and len(seen) < 32 and parent_id not in seen:
            seen.add(parent_id)
            try:
                parent = await self.runtime.services.store.accepted_request(parent_id)
            except LookupError:
                return False
            if (parent.initiator != granted.initiator or parent.authority != granted.authority
                    or parent.audience != granted.audience or parent.ingress_id != granted.ingress_id
                    or parent.deferred):
                return False
            if inherited_sources:
                available = await self.runtime.services.store.document_sources(granted, run_id=parent_id)
                if not inherited_sources.issubset(available):
                    return False
            if parent.request.session_id == granted.session_id:
                return not inherited_sources or parent.author == granted.authority
            if inherited_sources and parent.author.kind != "agent":
                return False
            parent_id = parent.parent_run_id
        return False

    async def _private_root_id(self, viewer):
        conn = await self.agent.memory_db._ensure_connected()
        row = await (await conn.execute(
            "SELECT root_session_id FROM sessions_v2 WHERE id=? AND tenant_id=? "
            "AND agent_id=? AND deleted_at_ms IS NULL AND parent_session_id IS NOT NULL",
            (viewer.session_id, viewer.tenant_id, viewer.agent_id),
        )).fetchone()
        return row[0] if row and row[0] and row[0] != viewer.session_id else None

    async def approved_session(self, context, run_id, revisions):
        """Prove this executing child inherited these revisions from its private route."""
        from openagent_server.bridge_vault_access import is_owner_bridge_principal, owner_bridge_vault_turn

        if (not revisions or not is_owner_bridge_principal(context.initiator)
                or not context.parent_run_id or context.deferred or context.delegation_id):
            return None
        root_id = await self._private_root_id(context)
        if not root_id:
            return None
        root = replace(context, session_id=root_id, author=context.initiator,
                       parent_run_id=None, capabilities=())
        if not owner_bridge_vault_turn(root, self.agent.config):
            return None
        store = self.runtime.services.store
        try:
            child = await store.accepted_request(run_id)
        except LookupError:
            return None
        if (child.request.session_id != context.session_id or child.author != context.author
                or child.parent_run_id != context.parent_run_id or child.authority != context.authority
                or child.initiator != context.initiator or child.audience != context.audience
                or child.ingress_id != context.ingress_id or child.scopes != context.scopes
                or child.deferred or child.delegation_id):
            return None
        if not revisions.issubset(await store.document_sources(context, run_id=run_id)):
            return None
        if not await self._private_run_route(context, root, inherited_sources=revisions):
            return None
        if not await self.authorizer.authorize(root, "run.publish", ResourceRef("session", root.tenant_id, root_id),
                                               audience=root.audience):
            return None
        return root_id

    async def _bridge_history_viewer(self, request, viewer):
        """Use the certified private conversation only for its inherited note revisions."""
        from openagent_server.bridge_vault_access import is_owner_bridge_principal, owner_bridge_vault_turn

        if (not is_owner_bridge_principal(viewer.initiator)
                or owner_bridge_vault_turn(viewer, self.agent.config)):
            return viewer, None
        root_id = await self._private_root_id(viewer)
        if not root_id:
            return viewer, None
        root = await self.context(request, root_id)
        if (replace(viewer, session_id=root.session_id) != root
                or not owner_bridge_vault_turn(root, self.agent.config)):
            return viewer, None
        await self.runtime.authorize(root, "session.read", ResourceRef("session", root.tenant_id, root.session_id),
                                     audience=root.audience)
        store = self.runtime.services.store
        runs = await store.document_source_runs(viewer, viewer.session_id)
        if not runs:
            return viewer, None
        evidence = set()
        for run_id in runs:
            accepted = await store.accepted_request(run_id)
            if (accepted.request.session_id != viewer.session_id or accepted.author.kind != "agent"
                    or accepted.authority != root.authority or accepted.initiator != root.initiator
                    or accepted.audience != root.audience or accepted.ingress_id != root.ingress_id
                    or accepted.deferred or accepted.delegation_id or not accepted.parent_run_id):
                return viewer, None
            sources = frozenset(await store.document_sources(viewer, run_id=run_id))
            child = replace(viewer, author=accepted.author, parent_run_id=accepted.parent_run_id)
            if not sources or not await self._private_run_route(child, root, inherited_sources=sources):
                return viewer, None
            evidence.add((run_id, sources))
        return root, frozenset(evidence)

    async def _capability_context(self, context):
        from openagent_core.core.execution_origin import current_execution_origin
        from openagent_core.mcp.catalog import register_interactive_capabilities

        dashboard_leases = (
            await self.dashboards.leases_for_context(self.runtime.capabilities, context)
            if self.dashboards is not None
            else ()
        )
        registry = getattr(self.gateway, "capabilities", None)
        owner = await self._device_owner(context) if registry is not None else None
        if owner is None:
            return dashboard_leases
        origin = current_execution_origin()
        identity = current_on_behalf_identity()
        if origin is not None and (identity is None or identity.device_id != origin.device_id
                                   or origin.registry is not registry):
            raise PermissionError("Capability origin differs from the authenticated device")
        connections = registry.connections_for_owner(owner.tenant_id, owner.subject_id)
        # Old explicitly bound clients remain compatible; unknown owners never
        # become candidates for cross-device use.
        origins = [connection.origin(registry) for connection in connections]
        if origin is not None and origin not in origins:
            origins.append(origin)
        granted = []
        for target in origins:
            # A bridge certificate can carry several private sender routes.
            # Bind grants to the exact session too; another sender must never
            # reuse the first sender's cached authorization callback.
            import hashlib
            route = hashlib.sha256(f"{context.ingress_id}:{context.session_id}".encode()).hexdigest()
            namespace = (f"app/{route}/{target.device_id}/"
                         f"{target.client_instance_id}/{target.generation}/{target.auth_epoch}")
            leases = self._interactive_leases.get(namespace)
            if leases is None:
                leases = register_interactive_capabilities(
                    self.runtime.capabilities, target, source_namespace=namespace,
                    interaction_context=context,
                )
                if hasattr(leases, "__await__"):
                    leases = await leases
                for lease in leases:
                    self._interactive_sources[lease.source_id] = (context, owner)
                self._interactive_leases[namespace] = tuple(leases)
                self._interactive_origins[namespace] = (
                    target.device_id, target.client_instance_id, target.generation, target.auth_epoch)
            granted.extend(leases)
        return (*dashboard_leases, *granted)

    async def _consented_grant(self, context):
        """The active grant behind a deferred automation run, with its owner.

        Only a deferred run without ingress on an active, unrevoked grant whose
        definition is enabled and unchanged, and whose user principal is the
        run's initiator and authority, qualifies. Interactive turns never do.
        """
        import json
        from openagent_core.contracts import PrincipalRef
        from openagent_server.automation_authority import definition_digest

        if (not getattr(context, "deferred", False) or not context.delegation_id
                or context.ingress_id or context.capabilities):
            return None
        grant = await self.automations._grant(context.delegation_id)
        if grant is None:
            return None
        principal = PrincipalRef(**json.loads(grant["principal_json"]))
        if (principal.kind != "user" or context.initiator != principal
                or context.authority != principal):
            return None
        try:
            current = await self.automations.definition(grant["kind"], grant["definition_id"])
        except LookupError:
            return None
        if (not current.get("enabled", True)
                or definition_digest(grant["kind"], current) != grant["digest"]
                or not await self.automations.principal_active(principal)):
            return None
        return grant, principal

    async def _active_grant_owner(self, kind: str, definition_id: str):
        import json

        import aiosqlite
        from openagent_core.contracts import PrincipalRef

        async with aiosqlite.connect(self.agent.memory_db.db_path) as conn:
            row = await (await conn.execute(
                "SELECT principal_json FROM standalone_automation_grants "
                "WHERE kind=? AND definition_id=? AND revoked=0", (kind, definition_id),
            )).fetchone()
        return PrincipalRef(**json.loads(row[0])) if row else None

    async def lend_consented_devices(self, connection) -> None:
        """Lend a newly connected device to the automations its owner allowed."""
        from openagent_core.mcp.catalog import register_delegated_device_capabilities

        registry = getattr(self.gateway, "capabilities", None)
        catalog = getattr(self.runtime, "capabilities", None)
        if registry is None or catalog is None or getattr(connection, "owner_kind", "user") != "user":
            return
        tenant_id, owner = connection.network_id, connection.owner_handle
        for kind, definition_id in await self.device_consents.for_device(
                tenant_id=tenant_id, owner=owner, device_id=connection.device_id):
            principal = await self._active_grant_owner(kind, definition_id)
            if principal is None or principal.tenant_id != tenant_id or principal.subject_id != owner:
                continue
            origin = connection.origin(registry)
            namespace = (f"automation/{kind}/{definition_id}/{origin.device_id}/"
                         f"{origin.client_instance_id}/{origin.generation}/{origin.auth_epoch}")
            if namespace in self._lent_devices:
                continue
            source_ids = register_delegated_device_capabilities(
                catalog, origin, source_namespace=namespace, owner=principal, agent_id=self.agent.name)
            self._lent_devices[namespace] = {
                "kind": kind, "definition_id": definition_id, "device_id": origin.device_id,
                "owner": principal, "source_ids": tuple(source_ids),
                "origin_key": (origin.device_id, origin.client_instance_id,
                               origin.generation, origin.auth_epoch),
            }
            for source_id in source_ids:
                self._lent_sources[source_id] = namespace

    def _end_loans(self, predicate) -> None:
        from openagent_core.mcp.catalog import revoke_delegated_device_capabilities

        loans = getattr(self, "_lent_devices", None)
        if not loans:
            return
        for namespace, loan in tuple(loans.items()):
            if not predicate(loan):
                continue
            loans.pop(namespace, None)
            for source_id in loan["source_ids"]:
                self._lent_sources.pop(source_id, None)
            catalog = getattr(self.runtime, "capabilities", None)
            if catalog is not None:
                revoke_delegated_device_capabilities(catalog, loan["source_ids"])

    def revoke_automation_device(self, kind: str, definition_id: str, device_id: str) -> None:
        """End the loan a withdrawn consent had made, at once."""
        self._end_loans(lambda loan: (loan["kind"], loan["definition_id"], loan["device_id"])
                        == (kind, definition_id, device_id))

    async def _lent_device_allows(self, context, loan) -> bool:
        if loan is None:
            return False
        resolved = await self._consented_grant(context)
        if resolved is None:
            return False
        grant, principal = resolved
        return (grant["kind"] == loan["kind"] and grant["definition_id"] == loan["definition_id"]
                and principal == loan["owner"]
                and await self.device_consents.allows(
                    tenant_id=principal.tenant_id, owner=principal.subject_id,
                    device_id=loan["device_id"], kind=loan["kind"],
                    definition_id=loan["definition_id"]))

    async def authorize_agent_identity(self, actor):
        """Authorize editable persona management with the host's actual ingress.

        Device REST requests, mapped Slack/Discord turns, and explicitly trusted
        private bridge turns retain their own principals. Shared audiences,
        delegated/background runs, stale bindings and revoked mappings cannot
        rewrite the installation-wide persona.
        """
        from openagent_core.contracts import PrincipalRef, ResourceRef
        from openagent_core.runtime import current_runtime, current_execution_context
        from openagent_server.bridge_vault_access import owner_bridge_vault_turn

        context = current_execution_context()
        if context is None:
            if actor is None or actor.principal_type != "user" or actor.auth_kind != "device_cert":
                return False
            try:
                context = await self.authorizer.context_for_identity(actor, "__agent_identity__")
            except PermissionError:
                return False
            binding = await self.authorizer._binding(context)
            return bool(binding is not None and actor.handle == await self.directory.owner_handle()
                and await self.directory.principal_active(context.initiator))
        if current_runtime() is not self.runtime:
            return False
        principal = context.initiator
        if (context.deferred or context.delegation_id or context.parent_run_id
                or principal.kind != "user" or principal.authority != "openagent"
                or context.author != principal or context.authority != principal
                or context.audience != (principal,)):
            return False
        if actor is not None and (actor.auth_kind != "device_cert" or principal != PrincipalRef(
                "openagent", actor.tenant_id, actor.handle, actor.principal_type)):
            return False
        if not await self.directory.principal_active(principal):
            return False
        if not (principal.subject_id == await self.directory.owner_handle()
                or owner_bridge_vault_turn(context, self.agent.config)):
            return False
        return await self.authorizer.authorize(context, "run.publish",
            ResourceRef("session", context.tenant_id, context.session_id), audience=context.audience)

    async def _authorize_source(self, context, action, resource, *, audience=()):
        if action == "tool.discover_source_status":
            if resource.kind != "capability" or not audience or tuple(audience) != context.audience:
                return False
            # A configured source's name can itself be private. Recheck the
            # canonical conversation audience before applying the exact same
            # policy as discovery of an available source.
            if not await self.authorizer.authorize(
                context, "run.publish",
                ResourceRef("session", context.tenant_id, context.session_id),
                audience=audience,
            ):
                return False
            action = "tool.discover"
        if resource.kind in {"computer-project-version", "computer-task"}:
            return bool(self.project_tasks and await self.project_tasks.computer_access(context, action, resource))
        tool_action = action in {"tool.discover", "tool.call", "tool.publish"}
        source = resource.resource_id.rsplit("/", 1)[0] if resource.kind == "tool" else resource.resource_id
        if tool_action:
            lent = getattr(self, "_lent_sources", {}).get(source)
            if lent is not None:
                return await self._lent_device_allows(context, self._lent_devices.get(lent))
            # All durable sources, including personal connectors, require both
            # the automation's captured scope and the source's current policy.
            if context.delegation_id and f"capability:{source}" not in context.scopes:
                return False
        # This policy is host-owned. No MCP row or client-provided ownership
        # field can promote a personal capability into a shared-data source.
        if self.dashboards is not None:
            result = self.dashboards.authorize_source(
                context, action, resource, audience=audience
            )
            if result is not None:
                return result
        if tool_action:
            official = await self.official_connectors.authorize_source(context, resource)
            if official is not None:
                return official
        from openagent_server.management_access import MANAGE_AUTOMATION_DEFINITION

        if action == MANAGE_AUTOMATION_DEFINITION:
            return resource.kind == "automation" and await self.management_access.can_browse(context)
        if action.startswith("catalog.") or action.startswith("automation."):
            binding = await self.authorizer._binding(context)
            if (
                binding is not None
                and binding.identity.auth_kind == "device_cert"
                and context.initiator.kind == "user"
                and context.initiator.subject_id == await self.directory.owner_handle()
            ):
                return True
            if (str(context.ingress_id or "").startswith("channel:")
                    and not context.deferred and not context.delegation_id
                    and context.author == context.initiator == context.authority
                    and context.initiator.kind == "user"
                    and context.audience == (context.initiator,)
                    and context.initiator.subject_id == await self.directory.owner_handle()):
                return await self.authorizer._channel(context) is not None
            # An explicitly owner-bound private bridge turn authenticates as its own
            # principal, not the owner handle. It is already trusted for the
            # owner vault via the same policy; extend that exact trust to
            # catalog and automation management so scheduler/workflow/event
            # tools work from the bridge too.
            from openagent_server.bridge_vault_access import owner_bridge_vault_turn

            return owner_bridge_vault_turn(context, self.agent.config)
        if action in {"model.list", "model.use"}:
            return await self.authorizer.authorize(
                context,
                "run.read" if action == "model.list" else "run.execute",
                ResourceRef("session", context.tenant_id, context.session_id),
                audience=context.audience,
            )
        if not tool_action:
            return False
        owner = self._interactive_sources.get(source)
        if owner is not None:
            granted_context, granted_owner = owner
            return (context.initiator == granted_context.initiator
                    and context.authority == granted_context.authority
                    and context.ingress_id == granted_context.ingress_id
                    and context.audience == granted_context.audience
                    and await self._private_run_route(context, granted_context)
                    and await self._device_owner(granted_context) == granted_owner)
        # One catalog owns native module capabilities, external MCPs and
        # product sources. Pool membership is an implementation detail of the
        # optional MCP module and cannot authorize (or hide) the other kinds.
        catalog = getattr(self.runtime, "capabilities", None)
        if catalog is None or not catalog.has_source(source, context):
            return False
        if source in {"mcp", "mcp-manager"} and not await self.authorizer.authorize(
            context, "catalog.read", ResourceRef("capability", context.tenant_id, "*"),
            audience=context.audience,
        ):
            # The manager exposes configuration. Its availability is
            # independent of the caller's grants to use individual tools.
            return False
        policies = self.agent.config.get("runtime_tool_audiences") or {}
        domain = {"vault-gate": "vault", "skill-data": "skills"}.get(source, source)
        if policies.get(domain) == "installation":
            # This is an explicit sharing decision for this agent's corpus.
            # The network is only the identity directory, never a shared store.
            return all(
                [
                    value.tenant_id == context.tenant_id
                    and await self.directory.principal_active(value)
                    for value in context.audience
                ]
            )
        if domain in {"vault", "skills"}:
            if domain == "vault":
                from openagent_server.bridge_vault_access import (
                    owner_bridge_automation_vault,
                    owner_bridge_vault_turn,
                )

                if owner_bridge_vault_turn(context, self.agent.config):
                    return True
                if owner_bridge_automation_vault(
                    context, self.agent.config, getattr(self.agent, "name", None)
                ):
                    return True
            owner = await self.directory.owner_handle()
            return bool(
                owner
                and context.initiator.kind == "user"
                and context.initiator.subject_id == owner
                and context.audience == (context.initiator,)
            )
        return context.audience == (context.initiator,)


@web.middleware
async def bind_runtime_identity(request, handler):
    service = getattr(request.app.get("gateway"), "runtime_service", None)
    if (
        service is not None
        and request.get("device_cert") is not None
        and request.get("auth_kind") in {"device_cert", "agent"}
    ):
        try:
            await service.authorizer.bind_request(request)
        except PermissionError:
            raise web.HTTPForbidden(text="Device authorization changed") from None
    from openagent_core.memory.legacy_document_history import SessionProjectionGuard
    from openagent_core.workspace_administration import SessionInspection

    async def authorize_history(session_id):
        if service is None or service.runtime is None:
            raise PermissionError("The authorized session runtime is unavailable")
        context = await service.context(request, session_id)
        inspector = SessionInspection(service.agent.memory_db, service.authorizer, runtime=service.runtime)
        viewer, evidence = await service._bridge_history_viewer(request, context)
        await inspector.authorize(viewer, session_id)
        if evidence is not None:
            # A concurrent turn or ACL edit may have changed the receipts or recipients
            # while Core checked the note revisions. Publish only the same live lineage.
            current = await service.context(request, session_id)
            if current != context or await service._bridge_history_viewer(request, current) != (viewer, evidence):
                raise PermissionError("The private conversation history changed during authorization")

    projection = SessionProjectionGuard(authorize_history)
    request["openagent_session_projection"] = projection
    protected = (
        "/api/automations/",
        "/api/scheduled-tasks",
        "/api/events",
        "/api/workflows",
        "/api/workflow-runs",
        "/api/event-deliveries",
    )
    if request.path.startswith(protected):
        if service is None:
            raise web.HTTPServiceUnavailable(text="Automation management is not ready")
        from openagent_core.contracts import ResourceRef, require_authorized
        from openagent_server.management_access import MEMBER_AUTOMATION, is_shared_automation_request

        context = None
        try:
            context = await service.context(request, "__automation_management__")
            await require_authorized(
                service.authorizer,
                context,
                "automation.read" if request.method == "GET" else "automation.manage",
                ResourceRef("automation", context.tenant_id, request.path),
            )
        except PermissionError:
            if (context is None or not is_shared_automation_request(request.method, request.path)
                    or not await service.management_access.can_browse(context)):
                raise web.HTTPForbidden(text="Automation access is not authorized") from None
            request[MEMBER_AUTOMATION] = True
    if request.path.startswith(("/api/providers", "/api/models")):
        from openagent_server.provider_management import authorize_request

        await authorize_request(request)
        if request.method not in {"GET", "HEAD"}:
            if not hasattr(service, "provider_admin_lock"):
                service.provider_admin_lock = asyncio.Lock()
            async with service.provider_admin_lock:
                return await handler(request)
    response = await handler(request)
    try:
        db = getattr(getattr(request.app.get("gateway"), "agent", None), "memory_db", None)
        await projection.recheck(resolve_connection=getattr(db, "_ensure_connected", None))
    except (PermissionError, LookupError):
        raise web.HTTPNotFound(text="Session unavailable") from None
    return response


def _service(request) -> NativeRuntimeService:
    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None:
        raise web.HTTPServiceUnavailable(text="Runtime is not accepting work")
    return service


async def handle_submit(request):
    from openagent_core.memory.artifacts import ArtifactNotFound
    from openagent_identity.runtime_access import AccessContext
    from openagent_server.gateway.api.artifacts import normalize_turn_attachments

    try:
        body = await request.json()
        fields = {
            "run_id",
            "session_id",
            "idempotency_key",
            "input",
            "deadline_seconds",
            "attachments",
            "model_ref",
            "steer_run_id",
        }
        if not isinstance(body, dict) or set(body) - fields:
            raise ValueError("Unexpected run fields")
        if not all(
            isinstance(body.get(key), str) and body[key]
            for key in ("run_id", "session_id", "idempotency_key", "input")
        ):
            raise ValueError("Run, session, idempotency key and input are required")
        attachments = body.get("attachments", [])
        if not isinstance(attachments, list) or any(
            not isinstance(item, dict) for item in attachments
        ):
            raise ValueError("Attachments must be artifact descriptors")
        service = _service(request)
        context = await service.context(request, body["session_id"])
        if attachments:
            attachments = await normalize_turn_attachments(
                request.app["gateway"].agent.memory_db,
                attachments,
                session_id=body["session_id"],
                principal=AccessContext.from_request(request),
            )
        candidate = RunRequest(
            body["run_id"],
            body["session_id"],
            body["idempotency_key"],
            body["input"],
            body.get("deadline_seconds"),
            tuple(attachments),
            body.get("model_ref"),
            steer_run_id=body.get("steer_run_id"),
        )
        try:
            accepted = await service.runtime.accepted_request(candidate.run_id, context)
        except LookupError:
            accepted = None
        if accepted is not None:
            if (
                accepted.request != candidate
                or accepted.author != context.author
                or accepted.initiator != context.initiator
            ):
                raise IdempotencyConflict("Request differs from its durable acceptance")
            record = await service.runtime.get_run(candidate.run_id, context)
        else:
            record = await service.runtime.submit(candidate, context)
        return web.json_response(asdict(record), status=202)
    except IdempotencyConflict:
        return web.json_response({"error": "idempotency_conflict"}, status=409)
    except AdmissionCapacityExceeded:
        return web.json_response({"error": "runtime_busy"}, status=429, headers={"Retry-After": "1"})
    except ArtifactNotFound:
        return web.json_response({"error": "attachment_unavailable"}, status=404)
    except (ValueError, TypeError):
        return web.json_response({"error": "invalid_run_request"}, status=400)
    except PermissionError:
        return web.json_response({"error": "not_authorized"}, status=403)


async def _existing(request):
    service = _service(request)
    run_id = request.match_info["run_id"]
    # Store lookup only finds the resource identity. No run data is returned
    # before the public read authorization below succeeds.
    record = await service.store.get(run_id)
    if record is None:
        raise web.HTTPNotFound()
    try:
        context = await service.context(request, record.session_id)
    except PermissionError:
        raise web.HTTPNotFound() from None
    return service, run_id, context


async def handle_get(request):
    service, run_id, context = await _existing(request)
    try:
        return web.json_response(asdict(await service.runtime.get_run(run_id, context)))
    except PermissionError:
        raise web.HTTPForbidden() from None


async def handle_events(request):
    service, run_id, context = await _existing(request)
    try:
        cursor = int(request.query.get("after", "0"))
        if cursor < 0:
            raise ValueError()
        events = await service.runtime.events(run_id, cursor, context)
        return web.json_response({"events": [asdict(event) for event in events]})
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid event cursor") from None
    except PermissionError:
        raise web.HTTPForbidden() from None


async def handle_cancel(request):
    service, run_id, context = await _existing(request)
    try:
        return web.json_response(asdict(await service.runtime.cancel(run_id, context)))
    except PermissionError:
        raise web.HTTPForbidden() from None
