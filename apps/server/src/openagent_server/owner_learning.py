"""Private owner guidance and version-bound procedure editing."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import time
import asyncio
from openagent_server import (
    skill_impact,
    skill_reviewer,
    skill_care,
    skill_fusion,
    skill_prose,
    task_learning,
    member_learning,
    scheduled_reserve,
)
from openagent_server import owner_corrections
import hashlib
from openagent_server import procedure_learning as procedures
from openagent_core.prompts import PromptBlock
from openagent_core.tool_scope import current_tool_allowlist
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


REPORT = (
    "For a metrics report include separate Period: and Source: lines. "
    "If either is unavailable, state that explicitly. Never infer missing measurements."
)
_REQUEST = re.compile(r"^(?:metrics report|report metriche)(?:$|:)", re.I)
_PERIOD = re.compile(r"^(?:period|periodo):[ \t]*\S", re.I | re.M)
_SOURCE = re.compile(r"^(?:source|fonte):[ \t]*\S", re.I | re.M)


@dataclass
class Turn:
    context: object
    run: str
    used: bool = False
    active: bool = True
    name: str = "report"
    evidence: object = None
    style: str | None = None
    nomination: object = None
    expires: float = 0
    base_version: int = 0
    correction: owner_corrections.Correction | None = None
    complete: bool = False
    last_version: int = 0
    healthy_version: int = 0
    correct_until: float = 0
    needs_review: bool = False
    previous: str | None = None
    receipt: str | None = None
    edition: int = 0


def report_request(request):
    return (
        isinstance(request.input, str)
        and _REQUEST.match(request.input.strip())
        and not getattr(request, "steer_run_id", None)
    )


def complete_report(output):
    return bool(
        isinstance(output, str) and _PERIOD.search(output) and _SOURCE.search(output)
    )


def select(proposal):
    return "report" if proposal == "verified-report" else None


class OwnerLearning:
    def __init__(
        self,
        agent,
        directory,
        authorizer,
        tenant,
        owner,
        connection,
        *,
        learn_procedures=False,
        reserves=None,
        skip_marker=None,
    ):
        self.agent, self.directory = agent, directory
        self.authorizer = authorizer
        self.tenant, self.owner = tenant, owner
        self.turn = ContextVar("owner_report_turn", default=None)
        self.closed = False
        self.learn_procedures = learn_procedures
        self.task_hints = {}
        self.member_pending = {}
        self.scheduled_parents = {}
        self.reserves = reserves or {}
        self.skip_marker = skip_marker
        self.refreshing = False
        self.pending = {}
        self.recent = {}
        self.completed_review = ContextVar("completed_report", default=None)
        scope = hashlib.sha256(
            json.dumps([tenant, owner, agent.name]).encode()
        ).hexdigest()
        actor = "owner-report-review"
        library = ReviewLibrary(
            connection, lambda s, a, op: not self.closed and (s, a) == (scope, actor)
        )
        self.workflow = ReviewWorkflow(library, scope, actor)
        self.reviews = set()
        if self.learn_procedures:
            skill_impact.install(connection)
            task_learning.install(connection)
            member_learning.install(connection)
        skill = AutomaticSkill(
            self.workflow,
            name="report",
            catalog={"report": REPORT},
            select=select,
            checks=[
                lambda s: s == REPORT,
                lambda s: "Source:" in s,
                lambda s: "Period:" in s,
                lambda s: "Never infer" in s,
            ],
        )
        self.detach = bind_automatic_skill(
            agent,
            skill,
            admit_session=self.admit,
            matches=self.matches,
            on_use=self.used,
            additional=self,
        )

    async def allowed(self, ctx):
        p = ctx.author
        if (
            self.closed
            or p.authority != "openagent"
            or p.kind != "user"
            or (p.tenant_id, p.subject_id) != (self.tenant, self.owner)
            or ctx.agent_id != self.agent.name
            or ctx.authority != p
            or ctx.initiator != p
            or ctx.audience != (p,)
            or ctx.parent_run_id
            or ctx.deferred
            or ctx.delegation_id
            or ctx.capabilities
            or getattr(ctx, "catalog_partition", None)
        ):
            return False
        try:
            return (
                await self.directory.owner_handle() == self.owner
                and await self.directory.principal_active(p)
                and await self.authorizer.authorize(
                    ctx,
                    "run.execute",
                    ResourceRef("session", self.tenant, ctx.session_id),
                    audience=ctx.audience,
                )
            )
        except (PermissionError, LookupError):
            return False

    async def admit(self, sid):
        ctx = self.completed_review.get()
        return bool(ctx and ctx.session_id == sid and await self.allowed(ctx))

    def procedure_turn(self):
        turn = self.turn.get()
        return turn is not None and turn.name != "report"

    def blocks(self, ctx):
        if self.learn_procedures and self.task_hints:
            hint = task_learning.guidance(self, ctx)
            if hint:
                return (PromptBlock("host.task_observation", "1", hint, "host"),)
        if (
            not self.procedure_turn()
            or not self.in_scope(ctx)
            or current_tool_allowlist() is not None
        ):
            return ()
        turn = self.turn.get()
        try:
            if turn.name == "member":
                return (PromptBlock("host.member_pattern", "1", turn.receipt, "host"),)
            if turn.name == "impact":
                blocks = skill_impact.block(self.workflow)
                if turn.receipt:
                    blocks += (PromptBlock("host.task_activity", "1", turn.receipt, "host"),)
                return blocks
            if turn.receipt is not None:
                return (PromptBlock("host.skill_editor", "1", turn.receipt, "host"),)
            if turn.correction or turn.needs_review:
                return ()
            row = procedures.healthy(self.workflow, turn.name)
            if not row or not self.unchanged(turn):
                return ()
            body = skill_fusion.resolve(self.workflow, turn.name, row)
            self.workflow.record_use(turn.name, row[0], turn.run)
            if not (getattr(ctx, "ingress_id", None) or "").startswith("channel:"):
                body = skill_prose.read(
                    self.workflow, turn.name, row[0], turn.run, body
                )
                if body is None:
                    return ()
            return (PromptBlock("host.automatic_skill", str(row[0]), body, "host"),)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Procedure lookup unavailable (%s)", type(error).__name__
            )
            return ()

    async def nominate(self, session, review, proposal):
        turn = self.turn.get()
        if (
            turn.correction
            or turn.needs_review
            or not review
            or not isinstance(proposal, str)
            or not proposal.strip()
            or turn.context.session_id != session
            or self.pending.get(turn.run) is not turn
        ):
            return
        # The Core background fork can flag a useful procedure but cannot
        # supply any of the instructions that will be installed.
        turn.nomination = procedures.nomination(proposal)
        await self.promote(turn)

    async def promote(self, turn):
        if not turn.evidence or not await self.allowed(turn.context):
            return
        if self.pending.get(turn.run) is not turn or time.monotonic() > turn.expires:
            return
        from openagent_core.core.config import skills_settings

        config = skills_settings(self.agent.config)
        if (
            not config.enabled
            or not config.review_enabled
            or config.review_mode != "propose"
        ):
            return
        flow = self.workflow
        used = flow._usage(turn.run)
        if used and set(flow.library.outcomes(flow.scope, flow.actor, *used)) & {
            "corrected",
            "reopened",
            "failed",
        }:
            self.pending.pop(turn.run, None)
            return
        if not self.unchanged(turn):
            return
        nominated = bool(
            turn.nomination and set(turn.evidence.steps) <= turn.nomination
        )
        if not (
            nominated
            or turn.style
            or turn.evidence.recovered
            or len(set(turn.evidence.steps)) >= 3
        ):
            return
        self.pending.pop(turn.run, None)
        if (
            turn.healthy_version
            and skill_prose.custom(flow, turn.name, turn.healthy_version)
            and not turn.style
        ):
            return
        # Forwarded content cannot lift an automatic pause.
        if (
            (getattr(turn.context, "ingress_id", None) or "").startswith("channel:")
            and not turn.healthy_version
            and flow.library.db.execute(
                "SELECT 1 FROM owner_skill_maintenance WHERE scope=? AND name=? AND reason='paused'",
                (flow.scope, turn.name),
            ).fetchone()
        ):
            return
        await procedures.qualify(
            flow,
            turn.name,
            turn.evidence,
            turn.style,
            turn.run,
            turn.context.session_id,
            nominated,
        )
        self.remember(turn)

    def versions(self, name):
        flow = self.workflow
        head = flow.library.read(flow.scope, flow.actor, name)
        healthy = procedures.healthy(flow, name)
        return (head[0] if head else 0, healthy[0] if healthy else 0)

    def unchanged(self, turn):
        used = self.workflow._usage(turn.run)
        return (
            turn.edition
            == skill_prose.number(self.workflow, turn.name, turn.healthy_version)
            and self.versions(turn.name)
            == (
                turn.base_version,
                turn.healthy_version,
            )
            and (not used or used == (turn.name, turn.healthy_version))
        )

    def remember(self, turn):
        if self.recent.get(turn.context.session_id) is not turn:
            return
        head, healthy = self.versions(turn.name)
        if head == turn.base_version and not self.unchanged(turn):
            turn.complete = False
            return
        if head != turn.base_version:
            # Only the version created by this exact run may advance the anchor.
            flow = self.workflow
            if not flow.library.db.execute(
                """
                SELECT 1 FROM review_versions v JOIN review_drafts d
                ON v.scope=d.scope AND v.proposal=d.id
                WHERE v.scope=? AND v.name=? AND v.version=? AND d.source IN (?,?)
            """,
                (
                    flow.scope,
                    turn.name,
                    head,
                    hashlib.sha256(turn.run.encode()).hexdigest(),
                    "auto:" + hashlib.sha256(turn.run.encode()).hexdigest(),
                ),
            ).fetchone():
                turn.complete = False
                return
        turn.last_version, turn.healthy_version = head, healthy
        turn.edition = skill_prose.number(self.workflow, turn.name, healthy)
        if not turn.complete:
            turn.correct_until = time.monotonic() + 600
        turn.complete = True

    async def review(self, turn, record, evidence, text, model_id, pin, options):
        try:
            async with asyncio.timeout(25):

                async def current():
                    from openagent_core.core.config import skills_settings

                    settings = skills_settings(self.agent.config)
                    return (
                        settings.enabled
                        and settings.review_enabled
                        and settings.review_mode == "propose"
                        and await self.allowed(turn.context)
                        and not self.closed
                        and self.recent.get(turn.context.session_id) is turn
                        and self.pending.get(turn.run) is turn
                        and time.monotonic() < turn.expires
                        and self.unchanged(turn)
                    )

                if not await current():
                    return
                rule = await skill_reviewer.classify(
                    self.agent,
                    turn.context,
                    self.authorizer,
                    model_id,
                    pin,
                    text,
                    options,
                    current,
                )
                if rule and await current():
                    turn.correction = rule
                    await self.correct(turn, record, evidence)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Owner classifier unavailable (%s)", type(error).__name__
            )
        finally:
            if self.pending.get(turn.run) is turn:
                self.pending.pop(turn.run, None)

    def launch_review(self, turn, record, evidence, request):
        if self.reviews or turn.used or self.recent.get(request.session_id) is not turn:
            return
        turn.used = True
        options = skill_reviewer.proposal(request.input, record.output, evidence)
        model = getattr(self.agent, "model", None)
        if not options or not model:
            return
        model_id = skill_reviewer.resolved_model(
            model, request.session_id, request.model_ref
        )
        if not model_id:
            return
        task = asyncio.create_task(
            self.review(
                turn,
                record,
                evidence,
                request.input,
                model_id,
                request.model_ref,
                options,
            )
        )
        self.reviews.add(task)
        task.add_done_callback(self.reviews.discard)

    async def correct(self, turn, record, evidence):
        from openagent_core.core.config import skills_settings

        config = skills_settings(self.agent.config)
        rule = turn.correction
        if (
            not config.enabled
            or not config.review_enabled
            or config.review_mode != "propose"
            or self.recent.get(turn.context.session_id) is not turn
            or time.monotonic() > turn.expires
            or not self.unchanged(turn)
            or not rule.confirmed(record.output, evidence)
        ):
            return
        flow = self.workflow
        if rule.withdraw:
            if turn.healthy_version:
                flow.library.feedback(
                    flow.scope,
                    flow.actor,
                    turn.name,
                    turn.healthy_version,
                    "withdraw:" + hashlib.sha256(turn.run.encode()).hexdigest(),
                    "corrected",
                )
                skill_impact.corrected(flow, turn.previous)
            return
        # A style correction cannot silently replace the observed workflow.
        await procedures.qualify(
            flow,
            turn.name,
            evidence if rule.steps else procedures.Evidence(),
            rule.style,
            turn.run,
            turn.context.session_id,
            bool(rule.steps),
            explicit=True,
        )
        self.remember(turn)
        if turn.complete and turn.last_version > turn.base_version:
            skill_impact.corrected(flow, turn.previous)

    async def observe_procedure(self, request, context, record, evidence):
        turn = self.pending.get(record.run_id)
        if (
            not turn
            or turn.context != context
            or (
                not skill_reviewer.candidate(request)
                if turn.needs_review
                else turn.correction != owner_corrections.parse(request)
                if turn.correction
                else turn.name != procedures.intent(request)
            )
            or getattr(record, "parent_run_id", None)
            or not await self.allowed(context)
        ):
            return
        passed = (
            record.status == "success"
            and not getattr(record, "cancel_requested", False)
            and isinstance(record.output, str)
            and bool(record.output.strip())
        )
        used = self.workflow._usage(record.run_id)
        if used:
            if used[0] != turn.name or not self.unchanged(turn):
                return
            if evidence.failed and record.status != "cancelled":
                self.workflow.outcome(turn.run, "result:" + turn.run, "failed")
        if not passed or evidence.invalid or evidence.failed:
            self.pending.pop(turn.run, None)
            return
        if turn.needs_review:
            self.launch_review(turn, record, evidence, request)
            return
        if turn.correction:
            self.pending.pop(turn.run, None)
            await self.correct(turn, record, evidence)
            return
        self.remember(turn)
        if procedures.temporary(request.input):
            self.pending.pop(turn.run, None)
            return
        turn.style = procedures.preference(request.input, record.output)
        if not turn.style and not evidence.recovered and len(set(evidence.steps)) < 2:
            self.pending.pop(turn.run, None)
            return
        turn.evidence = evidence
        await self.promote(turn)

    async def observe(self, request, context, record, evidence=None):
        """Join terminal evidence only to the verified turn that requested it."""
        if (
            self.closed
            or record.run_id != request.run_id
            or record.session_id != context.session_id
            or request.session_id != context.session_id
            or record.tenant_id != context.tenant_id
        ):
            return
        if context.author.subject_id != self.owner:
            await member_learning.observe(self, request, context, record, evidence)
            return
        try:
            if (
                self.learn_procedures
                and not getattr(record, "parent_run_id", None)
                and await self.allowed(context)
            ):
                try:
                    tracked = self.pending.get(record.run_id)
                    skill_impact.measure(
                        self.workflow,
                        record,
                        evidence,
                        complete_report(record.output),
                        eligible=bool(
                            tracked
                            and tracked.context == context
                            and not (
                                getattr(context, "ingress_id", None) or ""
                            ).startswith("channel:")
                            and tracked.name == procedures.intent(request)
                            and not procedures.temporary(request.input)
                        ),
                    )
                except Exception as error:
                    logging.getLogger(__name__).warning(
                        "Skill measurement unavailable (%s)", type(error).__name__
                    )
            if not report_request(request):
                if self.learn_procedures and evidence is not None:
                    tracked = self.pending.get(record.run_id)
                    await self.observe_procedure(request, context, record, evidence)
                    if (
                        tracked
                        and tracked.context == context
                        and record.status == "success"
                        and not getattr(record, "cancel_requested", False)
                        and not evidence.invalid
                        and not evidence.failed
                        and not procedures.temporary(request.input)
                        and self.workflow._usage(record.run_id)
                        == (tracked.name, tracked.healthy_version)
                    ):
                        if not skill_prose.custom(
                            self.workflow, tracked.name, tracked.healthy_version
                        ):
                            skill_fusion.launch(self, tracked, request)
                        skill_prose.launch(self, tracked, request)
                return
            if not await self.allowed(context):
                return
            passed = record.status == "success" and complete_report(record.output)
            if self.workflow._usage(record.run_id):
                result = "verified" if passed else "failed"
                self.workflow.outcome(record.run_id, "result:" + record.run_id, result)
            elif passed:
                token = self.completed_review.set(context)
                try:
                    await self.agent.receive_skill_proposal(
                        parent_session_id=context.session_id,
                        review_session_id=hashlib.sha256(
                            record.run_id.encode()
                        ).hexdigest(),
                        proposal="verified-report",
                        usage={},
                    )
                finally:
                    self.completed_review.reset(token)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Report review unavailable (%s)", type(error).__name__
            )

    async def feedback(self, runtime, context, run_id, event_id, outcome):
        """For trusted host result adapters only, never a tool or model decision."""
        if outcome not in ("corrected", "reopened", "failed") or not await self.allowed(
            context
        ):
            raise PermissionError("Invalid feedback")
        record = await runtime.get_run(run_id, context)
        if (
            record.session_id != context.session_id
            or record.tenant_id != self.tenant
            or record.run_id != run_id
            or not record.terminal
            or not await self.allowed(context)
        ):
            raise PermissionError("Result is outside the authorized session")
        waiting = self.pending.pop(run_id, None)
        flow = self.workflow
        lib = flow.library
        lib._check(flow.scope, flow.actor, "feedback")
        learned = lib.db.execute(
            """
            SELECT v.name,v.version FROM review_versions v JOIN review_drafts d
            ON v.scope=d.scope AND v.proposal=d.id WHERE v.scope=? AND d.source IN (?,?)
            AND v.name LIKE 'procedure-%'
        """,
            (
                flow.scope,
                hashlib.sha256(run_id.encode()).hexdigest(),
                "auto:" + hashlib.sha256(run_id.encode()).hexdigest(),
            ),
        ).fetchone()
        if learned:
            if self.learn_procedures and skill_prose.number(flow, *learned):
                return False
            return lib.feedback(
                flow.scope, flow.actor, *learned, "feedback:" + event_id, outcome
            )
        if waiting and not flow._usage(run_id):
            return True
        if self.learn_procedures and skill_prose.stale(
            flow, run_id, flow._usage(run_id)
        ):
            return False
        changed = flow.outcome(run_id, "feedback:" + event_id, outcome)
        if changed and self.learn_procedures and outcome in ("corrected", "reopened"):
            skill_impact.corrected(flow, run_id)
        return changed

    def in_scope(self, ctx):
        turn = self.turn.get()
        return bool(
            turn
            and turn.active
            and turn.context == ctx
            and turn.run == current_run_id()
        )

    def matches(self, ctx):
        turn = self.turn.get()
        return bool(
            turn
            and turn.name == "report"
            and turn.active
            and turn.context == ctx
            and turn.run == current_run_id()
        )

    def used(self, ctx, version):
        turn = self.turn.get()
        if not turn.used:
            self.workflow.record_use("report", version, turn.run)
            turn.used = True

    @asynccontextmanager
    async def request_scope(self, request, context, runtime):
        # Every intervening request consumes the prior anchor, even when
        # excluded, failed, unrecognized or still in flight.
        sid = context.session_id
        prior = self.recent.pop(sid, None)
        marker = object()
        if self.learn_procedures:
            if len(self.recent) >= 128:
                self.recent.pop(next(iter(self.recent)))
            self.recent[sid] = marker
        turn = (
            Turn(context, request.run_id)
            if report_request(request) and await self.allowed(context)
            else None
        )
        if (
            turn is None
            and current_tool_allowlist() is None
            and self.learn_procedures
            and request.session_id == sid
            and await self.allowed(context)
        ):
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v.expires > now}
            from openagent_core.core.config import skills_settings

            config = skills_settings(self.agent.config)
            enabled = (
                config.enabled
                and config.review_enabled
                and config.review_mode == "propose"
            )
            channel = (getattr(context, "ingress_id", None) or "").startswith(
                "channel:"
            )
            command = skill_prose.command(request) if enabled else None
            if command and not channel and self.recent.get(sid) is marker:
                try:
                    receipt = await skill_prose.manage(
                        self, context, marker, request, command
                    )
                except Exception as error:
                    logging.getLogger(__name__).warning(
                        "Skill editor unavailable (%s)", type(error).__name__
                    )
                    receipt = "Editor unavailable. Do not claim a new revision."
                if self.recent.get(sid) is marker and await self.allowed(context):
                    turn = Turn(context, request.run_id, name="editor", receipt=receipt)
            rule = None if command else owner_corrections.parse(request)
            name = None if command else procedures.intent(request)
            if (
                enabled
                and not channel
                and not request.attachments
                and not request.steer_run_id
                and request.input.strip().casefold()
                in ("efficacia skill", "skill effectiveness", "efficacia delle skill")
                and self.recent.get(sid) is marker
            ):
                activity = await scheduled_reserve.report(self)
                if self.recent.get(sid) is marker and await self.allowed(context):
                    turn = Turn(context, request.run_id, name="impact", receipt=activity)
            review = (
                not command
                and not rule
                and not name
                and not channel
                and skill_reviewer.candidate(request)
            )
            try:
                if rule or review:
                    name = None
                    if (
                        not channel
                        and isinstance(prior, Turn)
                        and not (
                            getattr(prior.context, "ingress_id", None) or ""
                        ).startswith("channel:")
                        and (
                            review
                            or not rule.semantic
                            or procedures.matches_topic(request.input, prior.name)
                        )
                        and prior.complete
                        and prior.correct_until > now
                        and prior.run != request.run_id
                        and prior.context.scopes == context.scopes
                        and prior.edition
                        == skill_prose.number(
                            self.workflow, prior.name, prior.healthy_version
                        )
                        and self.versions(prior.name)
                        == (prior.last_version, prior.healthy_version)
                    ):
                        name = prior.name
                        self.pending.pop(prior.run, None)
                if enabled and name and self.recent.get(sid) is marker:
                    if not channel and not rule and not review:
                        skill_care.maintain(self.workflow, name)
                    head, healthy = self.versions(name)
                    edition = skill_prose.number(self.workflow, name, healthy)
                    if channel and edition:
                        name = None
                if enabled and name and self.recent.get(sid) is marker:
                    turn = Turn(
                        context,
                        request.run_id,
                        name=name,
                        expires=prior.correct_until if review else now + 1800,
                        needs_review=review,
                        previous=prior.run if rule or review else None,
                        base_version=head,
                        healthy_version=healthy,
                        edition=edition,
                        correction=rule,
                    )
                    if len(self.pending) >= 128:
                        self.pending.pop(next(iter(self.pending)))
                    self.pending[turn.run] = turn
                    self.recent[sid] = turn
            except sqlite3.Error as error:
                logging.getLogger(__name__).warning(
                    "Procedure library unavailable (%s)", type(error).__name__
                )
        if turn is None and self.learn_procedures:
            hint = await member_learning.prepare(self, request, context)
            if hint:
                turn = Turn(context, request.run_id, name="member", receipt=hint)
        token = self.turn.set(turn)
        try:
            yield await scheduled_reserve.select(self, request, context, runtime) if self.reserves else request
        finally:
            if turn:
                turn.active = False
            self.turn.reset(token)

    def close(self):
        if not self.closed:
            self.closed = True
            for task in self.reviews:
                task.cancel()
            self.member_pending.clear()
            self.scheduled_parents.clear()
            self.pending.clear()
            self.recent.clear()
            self.detach()
            self.workflow.library.db.close()


def configured_learning(agent, directory, authorizer, environment):
    """Enable only by an explicit host grant and a pre-provisioned private directory."""
    if environment.get("OPENAGENT_OWNER_REPORT_LEARNING") != "1":
        return None
    tenant, owner, directory_path = (
        environment[k]
        for k in (
            "OPENAGENT_REPORT_TENANT",
            "OPENAGENT_REPORT_OWNER",
            "OPENAGENT_REPORT_DIRECTORY",
        )
    )
    root = Path(directory_path)
    info = root.lstat()
    if (
        not tenant.strip()
        or not owner.strip()
        or not root.is_absolute()
        or root.resolve() != root
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("Invalid report learning grant")
    path = root / "reports.sqlite"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("Unsafe report library")
    finally:
        os.close(fd)
    conn = sqlite3.connect(path, timeout=0.05)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        return OwnerLearning(
            agent,
            directory,
            authorizer,
            tenant,
            owner,
            conn,
            learn_procedures=environment.get("OPENAGENT_PROCEDURE_LEARNING") == "1",
            reserves=scheduled_reserve.policy(environment),
            skip_marker=environment.get("OPENAGENT_TASK_SKIP_MARKER"),
        )
    except BaseException:
        conn.close()
        raise
