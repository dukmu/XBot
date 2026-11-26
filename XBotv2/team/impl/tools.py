"""The optional team tool uses the same operations as HTTP clients."""

from hashlib import sha256
from typing import Literal

from pydantic import ValidationError

from XBotv2.core.api.tools import ToolInvocation, failed_text, succeeded_text
from XBotv2.protocol.api.models import OperationThreadScope, WireModel
from XBotv2.team.api.models import (
    After,
    ByIds,
    Count,
    Latest,
    ManageRequest,
    PublishRequest,
    ReadRequest,
)
from XBotv2.team.impl.storage import TeamFailure


class ReadParameters(WireModel):
    mode: Literal["count", "latest", "ids", "after"] = "latest"
    count: int | None = None
    ids: tuple[str, ...] = ()
    after: str = ""

    def selection(self):
        if self.mode == "count":
            return Count(total=True)
        if self.mode == "latest":
            return Latest(latest=10 if self.count is None else self.count)
        if self.mode == "ids":
            return ByIds(ids=self.ids)
        return After(after=self.after, count=self.count)


class TeamTools:
    def __init__(self, service, actor: OperationThreadScope):
        self.service = service
        self.actor = actor

    async def team(
        self,
        action: Literal["list", "create", "update", "dissolve", "publish", "read"],
        team_id: str = "",
        name: str | None = None,
        members: list[str] | None = None,
        expected_revision: int | None = None,
        text: str = "",
        mentions: list[str] | None = None,
        notify: Literal["none", "mentions", "all"] = "mentions",
        delivery: Literal["queue", "steer"] = "steer",
        selection: dict | None = None,
        *,
        invocation: ToolInvocation,
    ):
        """Manage the same-session team board and publish messages to its members.

        List returns your teams. Create takes name and existing member thread IDs.
        The creator becomes manager and a member. Only the manager can update
        name or members, or dissolve the team. Supply expected_revision to check
        for concurrent edits. Publish takes team_id and text; mentions must be
        members. Use notify=none to save without waking anyone, or all to notify
        every other member. Delivery can steer or queue. Read with team_id and a
        selection mode of count, latest, ids, or after. Latest defaults to ten
        messages. After starts after the supplied message ID and accepts a count.
        """
        try:
            identity = None
            if invocation is not None:
                parts = (self.actor.thread_id, invocation.assistant_message_id, invocation.call_id)
                identity = "tool-" + sha256("\0".join(parts).encode()).hexdigest()
            if action == "list":
                result = await self.service.list(self.actor)
            elif action == "publish":
                result = await self.service.publish(
                    PublishRequest(
                        actor=self.actor,
                        team_id=team_id,
                        text=text,
                        mentions=mentions or (),
                        notify=notify,
                        delivery=delivery,
                        operation_id=identity,
                    )
                )
            elif action == "read":
                result = await self.service.read(
                    ReadRequest(
                        actor=self.actor,
                        team_id=team_id,
                        selection=ReadParameters.model_validate(selection or {}).selection(),
                    )
                )
            else:
                result = await self.service.manage(
                    ManageRequest(
                        actor=self.actor,
                        action=action,
                        team_id=team_id,
                        name=name,
                        members=members,
                        expected_revision=expected_revision,
                        operation_id=identity,
                    )
                )
        except TeamFailure as failure:
            return failed_text(failure.error.code, failure.error.message)
        except ValidationError as error:
            return failed_text("invalid_request", str(error))
        return succeeded_text(result.model_dump_json(exclude_none=True))
