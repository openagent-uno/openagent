"""Host approvals for the standalone gateway's native operation executor."""
from __future__ import annotations

from dataclasses import dataclass

from openagent_core.operations import OperationInvocation, StagedOperation


@dataclass(frozen=True, slots=True)
class ApprovedProjection:
    fingerprint: str
    operation: str
    version: int
    binding: str
    task: str
    resume_run_id: str | None = None


class ApprovedOperations:
    """An authenticated host owns the lookup, approved tools and inference route."""

    def __init__(self, definitions, *, lookup, inference):
        operations = tuple(definitions)
        if isinstance(inference, dict):
            from openagent_core.engine import AgentExecutor
            if not getattr(AgentExecutor, "supports_operation_routes", False):
                raise ValueError("Per-operation routes require updated Core support")
            inference = dict(inference)
            valid = (all(isinstance(op, StagedOperation) for op in operations)
                     and inference.keys() == {op.name for op in operations}
                     and all(callable(getattr(v, "complete", None)) for v in inference.values()))
        else:
            valid = callable(getattr(inference, "complete", None))
        if (not operations or not all(isinstance(op, StagedOperation) for op in operations)
                or len({op.name for op in operations}) != len(operations)
                or not callable(lookup) or not valid):
            raise ValueError("Invalid approved operation catalog")
        self._definitions = operations
        self._lookup = lookup
        self._inference = inference

    async def resolve(self, request, context):
        # The host must keep expired/revoked IDs distinguishable from ordinary chat.
        approval = await self._lookup(request.run_id, context)
        if approval is None:
            return None
        if (not isinstance(approval, ApprovedProjection)
                or type(approval.version) is not int
                or any(not isinstance(v, str) or not v.strip() for v in (approval.binding, approval.task))
                or (approval.resume_run_id is not None and
                    (not isinstance(approval.resume_run_id, str) or not approval.resume_run_id.strip()
                     or approval.resume_run_id == request.run_id))
                or approval.fingerprint != request.fingerprint(context)
                or context.session_id != request.session_id or context.deferred
                or context.delegation_id or context.parent_run_id
                or request.model_ref or request.attachments or request.steer_run_id
                or context.author != context.authority or context.initiator != context.authority
                or context.audience != (context.authority,)
                or not any(op.name == approval.operation and op.version == approval.version
                           for op in self._definitions)):
            raise PermissionError("The projection is not approved for this run")
        return OperationInvocation(approval.operation, {"binding": approval.binding, "task": approval.task},
                                   resume_run_id=approval.resume_run_id)

    def executor_options(self):
        return dict(operations=self._definitions, resolve_operation=self.resolve,
                    operation_inference=(self._inference.copy() if isinstance(self._inference, dict)
                                         else self._inference))
