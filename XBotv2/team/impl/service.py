"""Session-scoped team operations and notification delivery."""

from hashlib import sha256

from XBotv2.agentloop.api.contracts import AGENT_LOOP, InboxItem, RuntimeInput
from XBotv2.core.api.domain import InboxTarget, MessageId
from XBotv2.session.api.contracts import SessionNotFound, ThreadNotActive
from XBotv2.session.api.storage import THREAD_REPOSITORY
from XBotv2.team.api.journal import SHARED_TEAMS
from XBotv2.team.api.models import DeliveryResult, Published
from XBotv2.team.impl.shared_storage import SharedTeamStorage
from XBotv2.team.impl.storage import TeamFailure, TeamStorage


class TeamService:
    def __init__(self, context, backend, sessions, session_id):
        self.context = context
        self.sessions = sessions
        self.session_id = session_id
        self.native_storage = TeamStorage(backend, session_id)

    @property
    def journal(self):
        journal = self.context.get(SHARED_TEAMS, strict=False)
        if journal is not None and journal.session_id == self.session_id:
            return journal
        return None

    @property
    def storage(self):
        if journal := self.journal:
            return SharedTeamStorage(journal)
        return self.native_storage

    async def _thread(self, session_id, thread_id, *, active=False, durable=False):
        if session_id != self.session_id or not thread_id:
            raise TeamFailure(404, "thread_not_found", "Thread does not exist in this session")
        try:
            scope = await self.sessions.locate(session_id, thread_id)
        except ThreadNotActive as error:
            if active:
                raise TeamFailure(409, "thread_closed", "Thread is closed") from error
            if await self.sessions.thread_repository(session_id, thread_id).load() is not None:
                return
            raise TeamFailure(
                404, "thread_not_found", "Thread does not exist in this session"
            ) from error
        except (SessionNotFound, ValueError) as error:
            raise TeamFailure(
                404, "thread_not_found", "Thread does not exist in this session"
            ) from error
        if durable:
            await scope.require(THREAD_REPOSITORY).ensure()

    @staticmethod
    def _check_operation(identity):
        if identity == "":
            raise TeamFailure(400, "invalid_operation", "operation_id must be nonempty")

    async def manage(self, request):
        actor = request.actor
        await self._thread(actor.session_id, actor.thread_id, active=True)
        self._check_operation(request.operation_id)
        if result := await self.storage.before_manage(request):
            return result
        if request.action != "dissolve":
            for thread in request.members or ():
                await self._thread(actor.session_id, thread, durable=True)
        await self._thread(actor.session_id, actor.thread_id, active=True, durable=True)
        return await self.storage.manage(request)

    async def list(self, actor):
        await self._thread(actor.session_id, actor.thread_id)
        return await self.storage.list(actor.thread_id)

    async def read(self, request):
        await self._thread(request.actor.session_id, request.actor.thread_id)
        return await self.storage.read(request)

    async def publish(self, request):
        actor = request.actor
        await self._thread(actor.session_id, actor.thread_id, active=True, durable=True)
        self._check_operation(request.operation_id)
        team, message = await self.storage.publish(request)
        targets = team.members if request.notify == "all" else request.mentions
        deliveries = []
        if request.notify != "none":
            for thread in dict.fromkeys(targets):
                if thread != actor.thread_id and thread in team.members:
                    deliveries.append(await self._deliver(team, message, thread, request.delivery))
        return Published(message=message, deliveries=tuple(deliveries))

    async def _deliver(self, team, message, thread_id, delivery):
        parts = (b"team-notification", message.message_id.encode(), thread_id.encode())
        digest = sha256(
            b"".join(str(len(part)).encode() + b":" + part for part in parts)
        ).hexdigest()
        if (journal := self.journal) and journal.accepted_input(thread_id, digest):
            return DeliveryResult(thread_id=thread_id, accepted=True)
        try:
            scope = await self.sessions.locate(self.session_id, thread_id)
            loop = scope.require(AGENT_LOOP)
            target = (
                InboxTarget.NEXT_STEP
                if delivery == "steer" and loop.busy
                else InboxTarget.NEXT_TURN
            )
            await loop.submit_input(
                InboxItem(
                    id=MessageId(digest),
                    target=target,
                    input=RuntimeInput(
                        source="teams",
                        event="teams.message.published",
                        content=f"Team {team.name} [{team.team_id}]\nMessage {message.message_id} from {message.author}:\n{message.text}",
                    ),
                ),
                wake=True,
            )
        # Delivery failures belong to the target, even when its input plugin fails.
        except Exception as error:  # noqa: BLE001
            return DeliveryResult(thread_id=thread_id, error=str(error))
        return DeliveryResult(thread_id=thread_id, accepted=True)
