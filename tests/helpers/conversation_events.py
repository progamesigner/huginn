from collections.abc import Mapping, Sequence
from unittest.mock import MagicMock
from uuid import UUID

from pydantic import JsonValue

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.entities import (
    RoutingPolicy,
    TranscriptExecution,
    TurnPrompt,
    TurnRequest,
)
from app.features.blobs.config import BlobsConfig
from app.features.blobs.services import BlobService
from app.features.conversations.entities import Conversation, Part, Turn
from app.features.conversations.rendering import render_events
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.services import ConversationTranscriptStore, _draft
from app.features.interactions.entities import Interaction
from app.features.runs.locals import LocalRuns
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from lib.llm import LLMContract, Message
from lib.temporal import ClockManager
from tests.helpers.logging import make_logger


async def read_history(
    database: DatabaseContract,
    channel: str,
    chat: str,
) -> tuple[Message, ...]:
    async with database.transaction() as session:
        repository = ConversationRepository(session, GUIDManager(), ClockManager())
        conversation = await repository.get_or_create(channel, chat)
        events = await repository.read_events(conversation)
        context = await repository.render_context(events)
        return tuple(item.message() for item in render_events(events, context))


async def seed_events(
    repository: ConversationRepository,
    conversation: Conversation,
    agent: str,
    parts: Sequence[Part],
    usage: Mapping[str, JsonValue] | None = None,
) -> Turn:
    if conversation.event_conversation_id is None:
        raise ValueError('Missing event conversation')
    drafts = []
    for part in parts:
        values = dict[str, object](
            {'author': 'user', 'actor_external_id': 'test'}
            if part.role == 'user'
            else {
                'author': 'system',
            }
            if part.role == 'system' or part.kind == 'summary'
            else {
                'author': 'service',
                'api_key': 'test',
            }
            if agent == 'push'
            else {'author': 'agent', 'agent': agent},
        )
        payload = dict(part.payload)
        for key in ('blob', 'extracted_blob'):
            if isinstance(payload.get(key), str):
                try:
                    UUID(str(payload[key]))
                except ValueError:
                    payload.pop(key)
        draft = _draft(part.model_copy(update={'payload': payload}), **values)
        if part.kind in ('tool_call', 'tool_result', 'summary'):
            draft = draft.model_copy(update={'kind': part.kind})
        drafts.append(draft)
    events = await repository.events.append(conversation.event_conversation_id, drafts)
    return Turn(
        id=events[0].id,
        seq=events[-1].seq,
        agent=agent,
        parts=tuple(parts),
        usage=usage or {},
        created_at=events[0].occurred_at,
    )


async def start_card(
    database: DatabaseContract,
    card: Interaction,
    account: UUID,
) -> TranscriptExecution:
    clock, guid = ClockManager(), GUIDManager()
    store = ConversationTranscriptStore(
        database,
        guid,
        clock,
        MagicMock(spec=LLMContract),
        HuginnConfig(sections={'blobs': BlobsConfig()}),
        BlobService(database, guid, clock),
        logger=make_logger(),
    )
    agent = card.agent or 'scout'
    return await store.start(
        TurnRequest(
            channel=card.channel,
            chat=card.chat,
            policy=RoutingPolicy(agent=agent),
            prompts=(
                TurnPrompt(
                    text=card.answer_text(),
                    actor='telegram:42',
                    account=str(account),
                    interaction_id=card.id,
                ),
            ),
        ),
        agent,
        origin=RunOrigin(
            agent=agent,
            actor='telegram:42',
            channel=card.channel,
            chat=card.chat,
            account=str(account),
        ),
        timeout_s=60,
        runs=LocalRuns(database, guid, clock),
    )
