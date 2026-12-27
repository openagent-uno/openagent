"""Opt-in host binding for one qualified automatic skill on a dedicated agent."""


def bind_automatic_skill(agent, skill, *, admit_session, matches, on_use=None, additional=None):
    """Call after server startup, before accepting requests. Returns a detach callback.

    The host owns the skill library, session grants and execution predicate.
    No prompt text, wire message or agent configuration can grant access.
    """
    from openagent_core.core.config import skills_settings

    def enabled():
        settings = skills_settings(agent.config)
        return settings.enabled and settings.review_enabled and settings.review_mode == "propose"

    if not enabled():
        raise ValueError("Automatic qualification requires proposal-only review")
    if getattr(agent, "receive_skill_proposal", None) is not None:
        raise ValueError("A proposal receiver is already installed")
    previous = getattr(agent, "host_prompt_provider", None)
    automatic = skill.prompt_provider(matches)

    class CombinedProvider:
        def prompt_blocks(self, context):
            blocks = tuple(previous.prompt_blocks(context)) if previous is not None else ()
            if not attached():
                return blocks
            selected = tuple(automatic.prompt_blocks(context))
            if selected and on_use is not None:
                on_use(context, int(selected[0].revision))
            if additional and not selected:
                return blocks + additional.blocks(context)
            return blocks + selected

    provider = CombinedProvider()

    def attached():
        return (getattr(agent, "receive_skill_proposal", None) is receive
                and getattr(agent, "host_prompt_provider", None) is provider and enabled())

    async def receive(*, parent_session_id, review_session_id, proposal, usage):
        if not attached() or not parent_session_id:
            return None
        if additional and additional.procedure_turn():
            return await additional.nominate(parent_session_id, review_session_id, proposal)
        import inspect
        admitted = admit_session(parent_session_id)
        if inspect.isawaitable(admitted):
            admitted = await admitted
        if not attached() or admitted is not True:
            return None
        # The selected catalog entry is a complete replacement. Replay it
        # against the current head even if the review began on an older one.
        return await skill.receiver()(parent_session_id=parent_session_id,
                                      review_session_id=review_session_id,
                                      proposal=proposal, usage=usage)

    def detach():
        if getattr(agent, "receive_skill_proposal", None) is receive:
            agent.receive_skill_proposal = None
        if getattr(agent, "host_prompt_provider", None) is provider:
            agent.host_prompt_provider = previous

    agent.host_prompt_provider = provider
    agent.receive_skill_proposal = receive
    return detach
