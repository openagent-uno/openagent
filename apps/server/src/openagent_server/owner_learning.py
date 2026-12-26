"""Private owner report guidance. Only host-authored text can reach prompts."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
import re
import logging
from pathlib import Path
import sqlite3
import stat

from openagent_core.contracts import ResourceRef
from openagent_core.review_library import ReviewLibrary
from openagent_core.review_workflow import AutomaticSkill, ReviewWorkflow
from openagent_core.runtime import current_run_id
from openagent_server.automatic_skill import bind_automatic_skill


REPORT = ("For a metrics report include separate Period: and Source: lines. "
          "If either is unavailable, state that explicitly. Never infer missing measurements.")
_REQUEST = re.compile(r"^(?:metrics report|report metriche)(?:$|:)", re.I)
_PERIOD = re.compile(r"^(?:period|periodo):[ \t]*\S", re.I | re.M)
_SOURCE = re.compile(r"^(?:source|fonte):[ \t]*\S", re.I | re.M)


@dataclass
class Turn:
    context: object
    run: str
    used: bool = False
    active: bool = True


def report_request(request):
    return (isinstance(request.input, str) and _REQUEST.match(request.input.strip())
            and not getattr(request, "steer_run_id", None))


def complete_report(output):
    return bool(isinstance(output, str) and _PERIOD.search(output) and _SOURCE.search(output))


def select(proposal):
    return "report" if proposal == "verified-report" else None


class OwnerLearning:
    def __init__(self, agent, directory, authorizer, tenant, owner, connection):
        self.agent, self.directory = agent, directory
        self.authorizer = authorizer
        self.tenant, self.owner = tenant, owner
        self.turn = ContextVar("owner_report_turn", default=None)
        self.closed = False
        self.completed_review = ContextVar("completed_report", default=None)
        scope = hashlib.sha256(json.dumps([tenant, owner, agent.name]).encode()).hexdigest()
        actor = "owner-report-review"
        library = ReviewLibrary(connection, lambda s, a, op: not self.closed and (s, a) == (scope, actor))
        self.workflow = ReviewWorkflow(library, scope, actor)
        skill = AutomaticSkill(self.workflow, name="report", catalog={"report": REPORT}, select=select,
                               checks=[lambda s: s == REPORT, lambda s: "Source:" in s,
                                       lambda s: "Period:" in s, lambda s: "Never infer" in s])
        self.detach = bind_automatic_skill(agent, skill, admit_session=self.admit,
                                           matches=self.matches, on_use=self.used)

    async def allowed(self, ctx):
        p = ctx.author
        if (self.closed or p.authority != "openagent" or p.kind != "user"
                or (p.tenant_id, p.subject_id) != (self.tenant, self.owner)
                or ctx.agent_id != self.agent.name or ctx.authority != p or ctx.initiator != p
                or ctx.audience != (p,) or ctx.parent_run_id or ctx.deferred or ctx.delegation_id
                or ctx.capabilities):
            return False
        try:
            return (await self.directory.owner_handle() == self.owner
                    and await self.directory.principal_active(p)
                    and await self.authorizer.authorize(
                        ctx, "run.execute", ResourceRef("session", self.tenant, ctx.session_id),
                        audience=ctx.audience))
        except (PermissionError, LookupError):
            return False

    async def admit(self, sid):
        ctx = self.completed_review.get()
        return bool(ctx and ctx.session_id == sid and await self.allowed(ctx))

    async def observe(self, request, context, record):
        """Learn only a fixed format from an authorized, successful report."""
        if (self.closed or not report_request(request) or record.run_id != request.run_id
                or record.session_id != context.session_id or request.session_id != context.session_id
                or record.tenant_id != context.tenant_id):
            return
        try:
            if not await self.allowed(context):
                return
            passed = record.status == "success" and complete_report(record.output)
            if self.workflow._usage(record.run_id):
                result = "verified" if passed else "failed"
                self.workflow.outcome(record.run_id, "result:" + record.run_id, result)
            elif passed:
                token = self.completed_review.set(context)
                try:
                    await self.agent.receive_skill_proposal(parent_session_id=context.session_id,
                        review_session_id=hashlib.sha256(record.run_id.encode()).hexdigest(),
                        proposal="verified-report", usage={})
                finally:
                    self.completed_review.reset(token)
        except Exception as error:
            logging.getLogger(__name__).warning("Report review unavailable (%s)", type(error).__name__)

    async def feedback(self, runtime, context, run_id, event_id, outcome):
        """For trusted host result adapters only, never a tool or model decision."""
        if outcome not in ("corrected", "reopened", "failed") or not await self.allowed(context):
            raise PermissionError("Invalid feedback")
        record = await runtime.get_run(run_id, context)
        if (record.session_id != context.session_id or record.tenant_id != self.tenant
                or record.run_id != run_id or not record.terminal or not await self.allowed(context)):
            raise PermissionError("Result is outside the authorized session")
        return self.workflow.outcome(run_id, "feedback:" + event_id, outcome)

    def matches(self, ctx):
        turn = self.turn.get()
        return bool(turn and turn.active and turn.context == ctx and turn.run == current_run_id())

    def used(self, ctx, version):
        turn = self.turn.get()
        if not turn.used:
            self.workflow.record_use("report", version, turn.run)
            turn.used = True

    @asynccontextmanager
    async def request_scope(self, request, context, runtime):
        turn = Turn(context, request.run_id) if report_request(request) and await self.allowed(context) else None
        token = self.turn.set(turn)
        try:
            yield request
        finally:
            if turn:
                turn.active = False
            self.turn.reset(token)

    def close(self):
        if not self.closed:
            self.closed = True
            self.detach()
            self.workflow.library.db.close()


def configured_learning(agent, directory, authorizer, environment):
    """Enable only by an explicit host grant and a pre-provisioned private directory."""
    if environment.get("OPENAGENT_OWNER_REPORT_LEARNING") != "1":
        return None
    tenant, owner, directory_path = (environment[k] for k in (
        "OPENAGENT_REPORT_TENANT", "OPENAGENT_REPORT_OWNER", "OPENAGENT_REPORT_DIRECTORY"))
    root = Path(directory_path)
    info = root.lstat()
    if (not tenant.strip() or not owner.strip() or not root.is_absolute() or root.resolve() != root
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Invalid report learning grant")
    path = root / "reports.sqlite"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe report library")
    finally:
        os.close(fd)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        return OwnerLearning(agent, directory, authorizer, tenant, owner, conn)
    except BaseException:
        conn.close()
        raise
