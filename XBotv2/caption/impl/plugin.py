"""Session captioning plugin registration."""

from __future__ import annotations
from XBotv2.llm.api.contracts import LLM, MODEL
from XBotv2.session.api.contracts import SESSIONS

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.state import LOOP_STATE
from xcore.api.context import Context
from XBotv2.agentloop.api.events import Events
from XBotv2.caption.api.models import CaptionConfig
from XBotv2.caption.impl.service import CaptionService
from XBotv2.caption.impl.tools import build_caption_tool
from XBotv2.loader.api.facets import facet


@facet(
    inject=(TOOLS, LLM, MODEL, LOOP_STATE, 'thread_info', SESSIONS),
    provide=('caption',),
    config=CaptionConfig,
)
def mount_thread(ctx: Context, config: CaptionConfig) -> None:
    service = CaptionService(
        events=ctx,
        model=ctx.require(MODEL),
        providers=ctx.require(LLM),
        state=ctx.require(LOOP_STATE).metadata,
        sessions=ctx.require(SESSIONS),
        session_id=ctx.thread_info.session_id,
        config=config,
    )
    # An independent observer: it never short-circuits and must run even
    # when another listener answers BEFORE_CONTEXT first.
    ctx.on(Events.BEFORE_CONTEXT_BUILD, service._on_before_context, prepend=True)
    if config.allow_access:
        ctx.require(TOOLS).register(build_caption_tool(service))
    ctx.set("caption", service)
