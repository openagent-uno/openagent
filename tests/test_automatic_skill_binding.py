import sqlite3
from types import SimpleNamespace
import pytest

from openagent_server.automatic_skill import bind_automatic_skill


@pytest.mark.asyncio
async def test_catalog_binding_preserves_host_prompt_and_can_be_detached():
    from openagent_core.review_library import ReviewLibrary
    from openagent_core.review_workflow import AutomaticSkill, ReviewWorkflow

    conn = sqlite3.connect(":memory:")
    try:
        lib = ReviewLibrary(conn, lambda scope, actor, verb: scope == "team" and actor == "service")
        workflow = ReviewWorkflow(lib, "team", "service")
        skill = AutomaticSkill(workflow, name="reports", catalog={"check": "Check the period."},
                               select=str, checks=[lambda body: "period" in body])
        prior = SimpleNamespace(prompt_blocks=lambda context: ["existing"])
        agent = SimpleNamespace(config={"skills": {"enabled": True, "review_enabled": True}},
                                host_prompt_provider=prior)
        permitted = object()
        detach = bind_automatic_skill(agent, skill, admit_session=lambda sid: sid == "reports",
                                      matches=lambda ctx: ctx is permitted)
        receive = agent.receive_skill_proposal
        args = dict(review_session_id="child", proposal="check", usage={})
        assert await receive(parent_session_id="other", **args) is None
        assert agent.host_prompt_provider.prompt_blocks(permitted) == ("existing",)
        agent.config["skills"]["review_enabled"] = False
        assert await receive(parent_session_id="reports", **args) is None
        assert not workflow.library.pending("team", "service")
        agent.config["skills"]["review_enabled"] = True
        assert await receive(parent_session_id="reports", **args) == 1
        assert agent.host_prompt_provider.prompt_blocks(object()) == ("existing",)
        assert agent.host_prompt_provider.prompt_blocks(permitted)[1].text == "Check the period."
        cached = agent.host_prompt_provider
        agent.config["skills"]["enabled"] = False
        assert cached.prompt_blocks(permitted) == ("existing",)
        agent.config["skills"]["enabled"] = True
        agent.host_prompt_provider = prior
        assert cached.prompt_blocks(permitted) == ("existing",)
        agent.host_prompt_provider = cached
        workflow.record_use("reports", 1, "operation")
        workflow.outcome("operation", "result", "failed")
        assert agent.host_prompt_provider.prompt_blocks(permitted) == ("existing",)
        detach()
        assert agent.host_prompt_provider is prior and agent.receive_skill_proposal is None
        assert await receive(parent_session_id="reports", **args) is None
        agent.config["skills"]["review_mode"] = "write"
        with pytest.raises(ValueError):
            bind_automatic_skill(agent, skill, admit_session=bool, matches=bool)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_review_child_delivers_only_successful_catalog_proposals(monkeypatch):
    from openagent_core.core import child_session, skill_review
    from openagent_core.core.config import skills_settings
    from openagent_core.review_library import ReviewLibrary
    from openagent_core.review_workflow import AutomaticSkill, ReviewWorkflow

    conn = sqlite3.connect(":memory:")
    try:
        workflow = ReviewWorkflow(ReviewLibrary(conn, lambda *args: True), "team", "service")
        rule = "Verify the reporting month before summarizing."
        skill = AutomaticSkill(workflow, name="reports", catalog={"period": rule},
                               select=str, checks=[lambda body: "month" in body])
        agent = SimpleNamespace(config={"skills": {"enabled": True, "review_enabled": True}})
        detach = bind_automatic_skill(agent, skill, admit_session=lambda sid: sid == "reports",
                                      matches=lambda ctx: ctx == "authorized")
        results = iter([
            child_session.ChildSessionResult("a", "PROPOSE: period", failed=True),
            child_session.ChildSessionResult("b", "PROPOSE: Unregistered procedure"),
            child_session.ChildSessionResult("c", "PROPOSE: period"),
        ])

        async def child(**kwargs):
            return next(results)

        monkeypatch.setattr(child_session, "run_child_session", child)
        for expected in [(), (), (rule,)]:
            await skill_review.run_review(agent=agent, db=None, parent_session_id="reports",
                                          transcript="Report complete.",
                                          settings=skills_settings(agent.config))
            blocks = agent.host_prompt_provider.prompt_blocks("authorized")
            assert tuple(block.text for block in blocks) == expected
        detach()
    finally:
        conn.close()
