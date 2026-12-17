"""Upgrade schema to the v0.14 event-log and durable delivery model."""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection

revision = 'd0e1f2a3b410'
down_revision = 'b8c9d0e1f208'
branch_labels = None
depends_on = None

_OWNERS = ('agent_run', 'interaction')
_CHATS = (*_OWNERS, 'trigger_schedule', 'trigger_webhook', 'trigger_callback')
_CHAT_INDEXES = ('trigger_schedule', 'trigger_webhook', 'trigger_callback')
_LEGACY_TABLES = (
    'conversation_turn',
    'conversation_part',
    'conversation_anchor',
    'message_owner',
)
_TURN_POINTERS = ('summarized_through_turn_id', 'reset_through_turn_id')

_RENAMES = [
    ('chat', 'uq_conversation_channel', 'uq_chat_channel'),
    ('chat', 'pk_conversation', 'pk_chat'),
    (
        'conversation_turn',
        'fk_conversation_turn_conversation_id_conversation',
        'fk_conversation_turn_conversation_id_chat',
    ),
    (
        'legacy_conversation_session',
        'fk_conversation_session_conversation_id_conversation',
        'fk_legacy_conversation_session_conversation_id_chat',
    ),
    (
        'legacy_conversation_session',
        'fk_conversation_session_last_seen_turn_id_conversation_turn',
        'fk_legacy_conversation_session_last_seen_turn_id_conver_46ec',
    ),
    (
        'legacy_conversation_session',
        'pk_conversation_session',
        'pk_legacy_conversation_session',
    ),
    (
        'legacy_conversation_session',
        'uq_conversation_session_conversation_id',
        'uq_legacy_conversation_session_conversation_id',
    ),
    (
        'conversation_anchor',
        'fk_conversation_anchor_conversation_id_conversation',
        'fk_conversation_anchor_conversation_id_chat',
    ),
    (
        'interaction',
        'fk_interaction_conversation_id_conversation',
        'fk_interaction_chat_id_chat',
    ),
    (
        'trigger_schedule',
        'fk_trigger_schedule_conversation_id_conversation',
        'fk_trigger_schedule_chat_id_chat',
    ),
    (
        'agent_run',
        'fk_agent_run_conversation_id_conversation',
        'fk_agent_run_chat_id_chat',
    ),
    (
        'trigger_webhook',
        'fk_trigger_webhook_conversation_id_conversation',
        'fk_trigger_webhook_chat_id_chat',
    ),
    (
        'trigger_callback',
        'fk_trigger_callback_conversation_id_conversation',
        'fk_trigger_callback_chat_id_chat',
    ),
]

_TABLE_SQL = [
    """
CREATE TABLE conversation (
    chat_id UUID NOT NULL,
    thread_key TEXT DEFAULT '' NOT NULL,
    agent TEXT,
    last_seq BIGINT DEFAULT '0' NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    ended_at TIMESTAMP WITH TIME ZONE,
    id UUID NOT NULL,
    CONSTRAINT pk_conversation PRIMARY KEY (id),
    CONSTRAINT uq_conversation_chat_id UNIQUE (chat_id, id),
    CONSTRAINT ck_conversation_last_seq_nonnegative CHECK (last_seq >= 0),
    CONSTRAINT fk_conversation_chat_id_chat FOREIGN KEY(chat_id) REFERENCES chat (id) ON DELETE CASCADE
)
    """,
    """
CREATE TABLE conversation_event (
    conversation_id UUID NOT NULL,
    seq BIGINT NOT NULL,
    kind TEXT NOT NULL,
    author TEXT NOT NULL,
    account_id UUID,
    actor_external_id TEXT,
    actor_name TEXT,
    agent TEXT,
    api_key TEXT,
    reply_to_id UUID,
    target_id UUID,
    agent_run_id UUID,
    interaction_id UUID,
    trigger_schedule_id UUID,
    body JSONB NOT NULL,
    idempotency_key TEXT,
    idempotency_batch_size INTEGER,
    legacy BOOLEAN DEFAULT false NOT NULL,
    occurred_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    id UUID NOT NULL,
    CONSTRAINT pk_conversation_event PRIMARY KEY (id),
    CONSTRAINT uq_conversation_event_conversation_id UNIQUE (conversation_id, seq),
    CONSTRAINT uq_conversation_event_reference UNIQUE (conversation_id, id),
    CONSTRAINT fk_conversation_event_reply FOREIGN KEY(conversation_id, reply_to_id) REFERENCES conversation_event (conversation_id, id) ON DELETE CASCADE,
    CONSTRAINT fk_conversation_event_target FOREIGN KEY(conversation_id, target_id) REFERENCES conversation_event (conversation_id, id) ON DELETE CASCADE,
    CONSTRAINT ck_conversation_event_kind_known CHECK (kind IN ('message', 'tool_call', 'tool_result', 'card', 'answer', 'reaction', 'revision', 'retraction', 'steer', 'trigger', 'run_result', 'notice', 'summary')),
    CONSTRAINT ck_conversation_event_author_known CHECK (author IN ('user', 'agent', 'service', 'system')),
    CONSTRAINT ck_conversation_event_user_identity CHECK (author != 'user' OR account_id IS NOT NULL OR actor_external_id IS NOT NULL OR legacy),
    CONSTRAINT ck_conversation_event_agent_identity CHECK (author != 'agent' OR agent IS NOT NULL),
    CONSTRAINT ck_conversation_event_service_identity CHECK (author != 'service' OR api_key IS NOT NULL),
    CONSTRAINT ck_conversation_event_author_identity CHECK ((account_id IS NULL OR author = 'user') AND (agent IS NULL OR author = 'agent') AND (api_key IS NULL OR author = 'service')),
    CONSTRAINT ck_conversation_event_target_required CHECK (kind NOT IN ('reaction', 'revision', 'retraction') OR target_id IS NOT NULL),
    CONSTRAINT ck_conversation_event_seq_positive CHECK (seq > 0),
    CONSTRAINT ck_conversation_event_idempotency_identity CHECK (idempotency_key IS NULL OR api_key IS NOT NULL),
    CONSTRAINT fk_conversation_event_conversation_id_conversation FOREIGN KEY(conversation_id) REFERENCES conversation (id) ON DELETE CASCADE,
    CONSTRAINT fk_conversation_event_account_id_identity_account FOREIGN KEY(account_id) REFERENCES identity_account (id) ON DELETE SET NULL,
    CONSTRAINT fk_conversation_event_agent_run_id_agent_run FOREIGN KEY(agent_run_id) REFERENCES agent_run (id) ON DELETE SET NULL,
    CONSTRAINT fk_conversation_event_interaction_id_interaction FOREIGN KEY(interaction_id) REFERENCES interaction (id) ON DELETE SET NULL,
    CONSTRAINT fk_conversation_event_trigger_schedule_id_trigger_schedule FOREIGN KEY(trigger_schedule_id) REFERENCES trigger_schedule (id) ON DELETE SET NULL
)
    """,
    """
CREATE TABLE conversation_event_blob (
    event_id UUID NOT NULL,
    position INTEGER NOT NULL,
    blob_id UUID NOT NULL,
    CONSTRAINT pk_conversation_event_blob PRIMARY KEY (event_id, position),
    CONSTRAINT ck_conversation_event_blob_position_nonnegative CHECK (position >= 0),
    CONSTRAINT fk_conversation_event_blob_event_id_conversation_event FOREIGN KEY(event_id) REFERENCES conversation_event (id) ON DELETE CASCADE,
    CONSTRAINT fk_conversation_event_blob_blob_id_blob FOREIGN KEY(blob_id) REFERENCES blob (id) ON DELETE CASCADE
)
    """,
    """
CREATE TABLE conversation_event_message (
    event_id UUID NOT NULL,
    part SMALLINT NOT NULL,
    direction TEXT NOT NULL,
    channel TEXT NOT NULL,
    external_chat_id TEXT NOT NULL,
    external_message_id TEXT,
    status TEXT NOT NULL,
    claim_token UUID,
    attempts INTEGER DEFAULT '0' NOT NULL,
    ambiguous_replays SMALLINT DEFAULT '0' NOT NULL,
    delivery JSONB DEFAULT '{}'::jsonb NOT NULL,
    last_error TEXT,
    next_attempt_at TIMESTAMP WITH TIME ZONE,
    sent_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    id UUID NOT NULL,
    CONSTRAINT pk_conversation_event_message PRIMARY KEY (id),
    CONSTRAINT uq_conversation_event_message_event_id UNIQUE (event_id, part),
    CONSTRAINT ck_conversation_event_message_direction_known CHECK (direction IN ('in', 'out')),
    CONSTRAINT ck_conversation_event_message_status_known CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'received')),
    CONSTRAINT ck_conversation_event_message_part_nonnegative CHECK (part >= 0),
    CONSTRAINT ck_conversation_event_message_attempts_nonnegative CHECK (attempts >= 0),
    CONSTRAINT ck_conversation_event_message_ambiguity_bounds CHECK (ambiguous_replays BETWEEN 0 AND 1),
    CONSTRAINT ck_conversation_event_message_sending_lease CHECK ((status = 'sending') = (claim_token IS NOT NULL) AND (status != 'sending' OR next_attempt_at IS NOT NULL)),
    CONSTRAINT ck_conversation_event_message_received_message CHECK (direction != 'in' OR (status = 'received' AND external_message_id IS NOT NULL)),
    CONSTRAINT fk_conversation_event_message_event_id_conversation_event FOREIGN KEY(event_id) REFERENCES conversation_event (id) ON DELETE CASCADE
)
    """,
    """
CREATE TABLE conversation_session (
    conversation_id UUID NOT NULL,
    agent TEXT NOT NULL,
    executor TEXT,
    external_session_id TEXT,
    through_seq BIGINT,
    id UUID NOT NULL,
    CONSTRAINT pk_conversation_session PRIMARY KEY (id),
    CONSTRAINT uq_conversation_session_conversation_id UNIQUE NULLS NOT DISTINCT (conversation_id, agent, executor),
    CONSTRAINT ck_conversation_session_through_seq_nonnegative CHECK (through_seq IS NULL OR through_seq >= 0),
    CONSTRAINT fk_conversation_session_conversation_id_conversation FOREIGN KEY(conversation_id) REFERENCES conversation (id) ON DELETE CASCADE
)
    """,
    """
CREATE TABLE conversation_event_store_meta (
    singleton BOOLEAN DEFAULT true NOT NULL,
    dirty BOOLEAN DEFAULT false NOT NULL,
    id UUID NOT NULL,
    CONSTRAINT pk_conversation_event_store_meta PRIMARY KEY (id),
    CONSTRAINT ck_conversation_event_store_meta_singleton_true CHECK (singleton),
    CONSTRAINT uq_conversation_event_store_meta_singleton UNIQUE (singleton)
)
    """,
]

_INDEX_SQL = [
    'CREATE UNIQUE INDEX uq_conversation_open ON conversation (chat_id, thread_key) WHERE ended_at IS NULL',
    'CREATE UNIQUE INDEX uq_conversation_event_idempotency ON conversation_event (api_key, idempotency_key) WHERE idempotency_key IS NOT NULL',
    'CREATE INDEX ix_conversation_event_interaction_id ON conversation_event (interaction_id) WHERE interaction_id IS NOT NULL',
    'CREATE INDEX ix_conversation_event_agent_run_id ON conversation_event (agent_run_id) WHERE agent_run_id IS NOT NULL',
    'CREATE INDEX ix_conversation_event_target_id ON conversation_event (target_id) WHERE target_id IS NOT NULL',
    "CREATE INDEX ix_conversation_event_summary ON conversation_event (conversation_id, seq DESC) WHERE kind = 'summary'",
    'CREATE INDEX ix_conversation_event_occurred_at ON conversation_event (occurred_at, id)',
    'CREATE INDEX ix_conversation_event_blob_blob_id ON conversation_event_blob (blob_id)',
    'CREATE UNIQUE INDEX uq_conversation_event_message_external ON conversation_event_message (channel, external_chat_id, external_message_id) WHERE external_message_id IS NOT NULL',
    "CREATE INDEX ix_conversation_event_message_due ON conversation_event_message (channel, next_attempt_at) WHERE direction = 'out' AND status IN ('pending', 'sending')",
    'CREATE INDEX ix_conversation_event_message_chat ON conversation_event_message (channel, external_chat_id)',
    "CREATE INDEX ix_conversation_event_message_chat_active ON conversation_event_message (channel, external_chat_id, status) WHERE direction = 'out' AND status IN ('pending', 'sending')",
    "CREATE INDEX ix_interaction_pending_expires_at ON interaction (expires_at) WHERE status = 'pending'",
    "CREATE INDEX ix_agent_run_runner_queued ON agent_run (priority DESC, created_at, id) WHERE runtime_kind = 'runner' AND status = 'queued'",
]


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


def _actor(value: object) -> tuple[UUID | None, str | None]:
    if not isinstance(value, str) or not value:
        return None, None
    if value.startswith('user:'):
        return _uuid(value[5:]), None
    if value.startswith('anonymous:'):
        rest = value.removeprefix('anonymous:')
        parts = []
        for _ in range(3):
            length, separator, tail = rest.partition(':')
            if not separator or not length.isdecimal() or len(tail) < int(length):
                return None, None
            parts.append(tail[: int(length)])
            rest = tail[int(length) :]
            if len(parts) < 3:
                if not rest.startswith(':'):
                    return None, None
                rest = rest[1:]
        return (None, parts[2]) if not rest and parts[2] else (None, None)
    if ':' in value and not _uuid(value):
        provider, external = value.split(':', 1)
        if provider in {'telegram', 'http'} and external:
            return None, value
    return None, None


def convert_part(
    part: Mapping[str, Any],
    agent: str,
    api_key: str | None,
    blob_ids: set[UUID],
) -> tuple[dict[str, Any], list[UUID]]:
    raw = part['payload']
    body = dict(raw) if isinstance(raw, dict) else {'value': raw}
    account, external = _actor(body.pop('actor', None))
    blobs = []
    attachments = []
    for purpose, value in (
        ('original', part.get('blob_id')),
        ('original', body.pop('blob', None)),
        ('extracted', body.pop('extracted_blob', None)),
    ):
        blob = _uuid(value)
        if value is None:
            continue
        if blob is not None and blob in blob_ids:
            if blob not in blobs:
                blobs.append(blob)
            attachment = {'purpose': purpose, 'position': blobs.index(blob)}
            if attachment not in attachments:
                attachments.append(attachment)
        else:
            attachments.append({'purpose': purpose, 'unavailable': True})
    body.pop('blob', None)
    if attachments:
        body['attachments'] = attachments
    for key in body:
        if key.endswith(('_id', '_ids')) and key not in {'tool_call_id', 'call_id'}:
            raise ValueError(f'Unsupported legacy reference field: {key}')
    role, kind = part['role'], part['kind']
    author = {'user': 'user', 'system': 'system'}.get(role, 'agent')
    if role in {'assistant', 'tool'} and (agent == 'push' or api_key is not None):
        author = 'service' if api_key is not None else 'system'
    return {
        'kind': kind if kind in {'tool_call', 'tool_result', 'summary'} else 'message',
        'author': author,
        'account_id': account if author == 'user' else None,
        'actor_external_id': external if author == 'user' else None,
        'actor_name': body.pop('actor_name', None),
        'agent': agent if author == 'agent' else None,
        'api_key': api_key if author == 'service' else None,
        'legacy': role == 'user',
        'body': body
        | (
            {'media_kind': kind}
            if kind not in {'text', 'tool_call', 'tool_result', 'summary'}
            else {}
        ),
    }, blobs


def resolve_bindings(
    rows: Sequence[Mapping[str, Any]],
    conversations: Sequence[Mapping[str, Any]],
    direct: Mapping[UUID, UUID],
) -> dict[UUID, UUID]:
    segments = {row['id']: row for row in conversations}
    chats: dict[UUID, list[Mapping[str, Any]]] = {}
    for row in conversations:
        chats.setdefault(row['chat_id'], []).append(row)
    result = dict(direct)
    pending: dict[UUID, Mapping[str, Any]] = {
        row['id']: row
        for row in rows
        if row['chat_id'] is not None and row['id'] not in result
    }

    def fallback(row: Mapping[str, Any]) -> UUID:
        options = chats[row['chat_id']]
        ended = next((s for s in options if s['ended_at'] is not None), None)
        opened = next(s for s in options if s['ended_at'] is None)
        return cast(
            UUID,
            ended['id']
            if ended is not None and row['created_at'] <= ended['ended_at']
            else opened['id'],
        )

    while pending:
        resolved: dict[UUID, UUID] = {}
        for key, row in sorted(pending.items()):
            parent = row.get('parent_run_id')
            if (
                parent is not None
                and parent in result
                and segments[result[parent]]['chat_id'] == row['chat_id']
            ):
                resolved[key] = result[parent]
            elif parent not in pending:
                resolved[key] = fallback(row)
        if not resolved:
            visited: set[UUID] = set()
            cycles: set[UUID] = set()
            for start in pending:
                path: list[UUID] = []
                positions: dict[UUID, int] = {}
                current: UUID | None = start
                while (
                    current is not None
                    and current in pending
                    and current not in visited
                ):
                    if current in positions:
                        cycles.update(path[positions[current] :])
                        break
                    positions[current] = len(path)
                    path.append(current)
                    current = cast(UUID | None, pending[current].get('parent_run_id'))
                visited.update(path)
            resolved = {key: fallback(pending[key]) for key in cycles}
        result.update(resolved)
        pending = {key: row for key, row in pending.items() if key not in resolved}
    return result


def active(
    run: Mapping[str, Any] | None,
    interaction: Mapping[str, Any] | None,
    now: datetime,
) -> bool:
    return bool(
        (run and run['status'] in ('queued', 'running', 'waiting_for_input'))
        or (
            interaction
            and interaction['status'] == 'pending'
            and interaction['expires_at'] > now
        ),
    )


def resolve_owner(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    if len({row['api_key'] for row in rows}) != 1:
        return None
    newest = max(rows, key=lambda row: (row['created_at'], row['id']))
    return dict(newest) | {
        'interaction_ids': sorted(
            {identifier for row in rows for identifier in row['interaction_ids']},
        ),
        'deleted': any(row['deleted'] for row in rows),
    }


def _insert(connection: Connection, table: str, values: dict[str, Any]) -> None:
    columns = [
        sa.column(key, JSONB() if key in ('body', 'delivery') else None)
        for key in values
    ]
    connection.execute(sa.insert(sa.table(table, *columns)).values(**values))


def _rows(connection: Connection, table: str) -> list[Mapping[str, Any]]:
    target = sa.table(table)
    return list(
        connection.execute(
            sa.select(sa.literal_column('*')).select_from(target),
        ).mappings(),
    )


def _backfill_events(connection: Connection) -> None:
    accounts = set(connection.scalars(sa.text('SELECT id FROM identity_account')))
    blob_ids = set(connection.scalars(sa.text('SELECT id FROM blob')))
    for chat in connection.execute(
        sa.text('SELECT * FROM chat ORDER BY id'),
    ).mappings():
        turns = list(
            connection.execute(
                sa.text(
                    'SELECT * FROM conversation_turn WHERE conversation_id = :id ORDER BY id',
                ),
                {'id': chat['id']},
            ).mappings(),
        )
        turn_ids = {turn['id'] for turn in turns}
        for name in _TURN_POINTERS:
            if chat[name] is not None and chat[name] not in turn_ids:
                raise ValueError(f'Boundary belongs to another chat: {chat["id"]}')
        boundary = chat['reset_through_turn_id']
        reset_at = next((t['created_at'] for t in turns if t['id'] == boundary), None)
        segments = [False, True] if boundary is not None else [True]
        turn_events: dict[UUID, list[dict[str, Any]]] = {}
        turn_replies: dict[UUID, dict[str, Any]] = {}
        turn_conversations: dict[UUID, UUID] = {}
        conversations: dict[bool, UUID] = {}
        for is_open in segments:
            selected = [
                t for t in turns if boundary is None or (t['id'] > boundary) == is_open
            ]
            identifier = uuid4()
            conversations[is_open] = identifier
            started = min(
                (t['created_at'] for t in selected),
                default=chat['created_at'],
            )
            if is_open and reset_at is not None:
                started = max(started, reset_at)
            _insert(
                connection,
                'conversation',
                {
                    'id': identifier,
                    'chat_id': chat['id'],
                    'started_at': started,
                    'ended_at': None if is_open else reset_at,
                },
            )
            seq = 0
            summaries = []
            for turn in selected:
                turn_conversations[turn['id']] = identifier
                events = []
                api_keys = list(
                    connection.scalars(
                        sa.text("""
                    SELECT DISTINCT owner.api_key FROM conversation_anchor anchor
                    JOIN message_owner owner ON owner.channel = :channel
                      AND owner.chat = :chat AND owner.external_message_id = anchor.external_message_id
                    WHERE anchor.turn_id = :turn AND anchor.conversation_id = :id
                      AND anchor.external_message_id NOT LIKE 'interaction:%'
                      AND anchor.external_message_id NOT LIKE 'push:%'
                """),
                        {
                            'channel': chat['channel'],
                            'chat': chat['external_id'],
                            'turn': turn['id'],
                            'id': chat['id'],
                        },
                    ),
                )
                api_key = api_keys[0] if len(api_keys) == 1 else None
                parts = connection.execute(
                    sa.text(
                        'SELECT * FROM conversation_part WHERE turn_id = :id ORDER BY seq',
                    ),
                    {'id': turn['id']},
                ).mappings()
                for part in parts:
                    event, blobs = convert_part(part, turn['agent'], api_key, blob_ids)
                    if event['author'] == 'user':
                        account = event['account_id']
                        payload = part['payload']
                        if account is None and (
                            not isinstance(payload, dict) or not payload.get('actor')
                        ):
                            account = turn['account_id']
                        event['account_id'] = account if account in accounts else None
                    seq += 1
                    event.update(
                        id=part['id'],
                        conversation_id=identifier,
                        seq=seq,
                        occurred_at=turn['created_at'],
                        agent_run_id=turn['agent_run_id'],
                    )
                    if part['kind'] == 'summary':
                        summaries.append(event)
                    events.append(event)
                    if part['role'] == 'assistant' and part['kind'] in {
                        'text',
                        'audio',
                        'document',
                        'image',
                        'video',
                        'block',
                    }:
                        turn_replies[turn['id']] = event
                    for position, blob_id in enumerate(blobs):
                        event.setdefault('_blobs', []).append((position, blob_id))
                turn_events[turn['id']] = events
            latest = summaries[-1] if summaries else None
            for turn in selected:
                for event in turn_events[turn['id']]:
                    if event['kind'] == 'summary':
                        covered = chat['summarized_through_turn_id']
                        event['body']['through_seq'] = (
                            sum(
                                len(turn_events[t['id']])
                                for t in selected
                                if covered is not None and t['id'] <= covered
                            )
                            if event is latest
                            and covered in turn_conversations
                            and turn_conversations[covered] == identifier
                            and turn['id'] > covered
                            else None
                        )
                    blobs = event.pop('_blobs', [])
                    _insert(connection, 'conversation_event', event)
                    for position, blob_id in blobs:
                        _insert(
                            connection,
                            'conversation_event_blob',
                            {
                                'event_id': event['id'],
                                'position': position,
                                'blob_id': blob_id,
                            },
                        )
            connection.execute(
                sa.text('UPDATE conversation SET last_seq = :seq WHERE id = :id'),
                {'seq': seq, 'id': identifier},
            )
        counters: dict[UUID, int] = {}
        anchors = connection.execute(
            sa.text(
                'SELECT * FROM conversation_anchor WHERE conversation_id = :id ORDER BY created_at, id',
            ),
            {'id': chat['id']},
        ).mappings()
        for anchor in anchors:
            external = anchor['external_message_id']
            events = turn_events.get(anchor['turn_id'], [])
            if not events or external.startswith(('interaction:', 'push:')):
                continue
            event = turn_replies.get(anchor['turn_id']) or events[-1]
            part_number = counters.get(event['id'], 0)
            if part_number > 32767:
                raise ValueError('Too many messages for one event')
            counters[event['id']] = part_number + 1
            _insert(
                connection,
                'conversation_event_message',
                {
                    'id': anchor['id'],
                    'event_id': event['id'],
                    'part': part_number,
                    'direction': 'out',
                    'channel': chat['channel'],
                    'external_chat_id': chat['external_id'],
                    'external_message_id': external,
                    'status': 'sent',
                    'sent_at': anchor['created_at'],
                },
            )
        sessions = connection.execute(
            sa.text(
                'SELECT * FROM legacy_conversation_session WHERE conversation_id = :id',
            ),
            {'id': chat['id']},
        ).mappings()
        for session in sessions:
            seen = session['last_seen_turn_id']
            if seen is not None and seen not in turn_conversations:
                raise ValueError(
                    f'Session boundary belongs to another chat: {session["id"]}',
                )
            identifier = (
                conversations[True] if seen is None else turn_conversations[seen]
            )
            through = (
                None
                if seen is None
                else sum(
                    len(turn_events[t['id']])
                    for t in turns
                    if t['id'] <= seen and turn_conversations[t['id']] == identifier
                )
            )
            _insert(
                connection,
                'conversation_session',
                {
                    'id': session['id'],
                    'conversation_id': identifier,
                    'agent': session['agent'],
                    'executor': session['executor'],
                    'external_session_id': session['external_session_id'],
                    'through_seq': through,
                },
            )


def _backfill_bindings_and_sessions(connection: Connection) -> None:
    conversations = _rows(connection, 'conversation')
    direct: dict[UUID, UUID] = {}
    candidates = connection.execute(
        sa.text("""
        SELECT t.agent_run_id AS owner, c.id AS conversation, t.id AS turn,
               t.id AS anchor FROM conversation_turn t
        JOIN chat h ON h.id = t.conversation_id
        JOIN conversation c ON c.chat_id = h.id
          AND ((h.reset_through_turn_id IS NOT NULL
                AND t.id <= h.reset_through_turn_id) = (c.ended_at IS NOT NULL))
        WHERE t.agent_run_id IS NOT NULL
        UNION ALL
        SELECT coalesce(a.agent_run_id, a.interaction_id), e.conversation_id,
               a.turn_id, a.id FROM conversation_anchor a
        JOIN chat h ON h.id = a.conversation_id
        JOIN conversation_event_message m ON m.channel = h.channel
          AND m.external_chat_id = h.external_id
          AND m.external_message_id = a.external_message_id
        JOIN conversation_event e ON e.id = m.event_id
        JOIN conversation c ON c.id = e.conversation_id AND c.chat_id = h.id
        WHERE a.agent_run_id IS NOT NULL OR a.interaction_id IS NOT NULL
        ORDER BY turn NULLS LAST, anchor
        """),
    )
    for row in candidates:
        direct.setdefault(row.owner, row.conversation)
    run_rows = list(
        connection.execute(
            sa.text('SELECT id, chat_id, parent_run_id, created_at FROM agent_run'),
        ).mappings(),
    )
    runs = resolve_bindings(
        run_rows,
        conversations,
        {r['id']: direct[r['id']] for r in run_rows if r['id'] in direct},
    )
    for table in _OWNERS:
        if table == 'agent_run':
            bindings = runs
        else:
            rows = list(
                connection.execute(
                    sa.text(
                        'SELECT id, chat_id, agent_run_id AS parent_run_id, created_at FROM interaction',
                    ),
                ).mappings(),
            )
            bindings = resolve_bindings(
                rows,
                conversations,
                runs | {r['id']: direct[r['id']] for r in rows if r['id'] in direct},
            )
            bindings = {r['id']: bindings[r['id']] for r in rows}
        for identifier, conversation in bindings.items():
            target = sa.table(table, sa.column('id'), sa.column('conversation_id'))
            connection.execute(
                target.update()
                .where(target.c.id == sa.bindparam('identifier'))
                .values(conversation_id=sa.bindparam('conversation')),
                {'identifier': identifier, 'conversation': conversation},
            )
    connection.execute(
        sa.text("""
        UPDATE conversation_anchor a SET event_id = coalesce(
            (SELECT e.id FROM conversation_event e
             JOIN conversation_part p ON p.id = e.id
             WHERE p.turn_id = a.turn_id AND p.role = 'assistant'
               AND p.kind IN ('text','audio','document','image','video','block')
             ORDER BY p.seq DESC LIMIT 1),
            (SELECT e.id FROM conversation_event e
             JOIN conversation_part p ON p.id = e.id
             WHERE p.turn_id = a.turn_id ORDER BY p.seq DESC LIMIT 1))
        WHERE a.turn_id IS NOT NULL
          AND a.external_message_id NOT LIKE 'interaction:%'
          AND a.external_message_id NOT LIKE 'push:%'
    """),
    )
    for row in connection.execute(
        sa.text("""
        SELECT DISTINCT ON (r.chat_id, r.agent, a.executor)
            c.id AS conversation_id, c.last_seq, r.agent, a.executor,
            r.output ->> 'session' AS external_session_id
        FROM agent_run r
        JOIN conversation c ON c.id = r.conversation_id AND c.chat_id = r.chat_id
        JOIN agent_run_attempt a ON a.agent_run_id = r.id
        WHERE c.ended_at IS NULL AND c.thread_key = ''
            AND r.status = 'succeeded' AND r.session_mode = 'shared'
            AND a.number = r.attempt_count AND a.status <> 'waiting_for_input'
            AND jsonb_typeof(r.output -> 'session') = 'string'
        ORDER BY r.chat_id, r.agent, a.executor, a.started_at DESC, a.id DESC
    """),
    ).mappings():
        connection.execute(
            sa.text("""
            INSERT INTO conversation_session
                (id, conversation_id, agent, executor, external_session_id, through_seq)
            VALUES (:id, :conversation, :agent, :executor, :external, :through)
            ON CONFLICT (conversation_id, agent, executor) DO UPDATE SET
                external_session_id = EXCLUDED.external_session_id,
                through_seq = EXCLUDED.through_seq
        """),
            {
                'id': uuid4(),
                'conversation': row['conversation_id'],
                'agent': row['agent'],
                'executor': row['executor'],
                'external': row['external_session_id'],
                'through': row['last_seq'],
            },
        )


def _backfill_outbox(connection: Connection) -> None:
    now = connection.execute(sa.text('SELECT clock_timestamp()')).scalar_one()
    chats = {row['id']: row for row in _rows(connection, 'chat')}
    conversations = _rows(connection, 'conversation')
    runs = {row['id']: row for row in _rows(connection, 'agent_run')}
    interactions = {row['id']: row for row in _rows(connection, 'interaction')}
    owner_groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for row in _rows(connection, 'message_owner'):
        owner_groups.setdefault(
            (row['channel'], row['chat'], row['external_message_id']),
            [],
        ).append(row)
    owners = {key: resolve_owner(rows) for key, rows in owner_groups.items()}
    mappings = {
        (row['channel'], row['external_chat_id'], row['external_message_id']): row
        for row in _rows(connection, 'conversation_event_message')
        if row['external_message_id'] is not None
    }
    events = {
        row['id']: dict(row)
        for row in connection.execute(
            sa.text(
                'SELECT e.* FROM conversation_event e WHERE e.id IN ('
                'SELECT event_id FROM conversation_anchor WHERE event_id IS NOT NULL '
                'UNION SELECT event_id FROM conversation_event_message)',
            ),
        ).mappings()
    }
    sources = list(_rows(connection, 'conversation_anchor'))
    anchored = {
        (
            chats[r['conversation_id']]['channel'],
            chats[r['conversation_id']]['external_id'],
            r['external_message_id'],
        )
        for r in sources
    }
    for key, owner in owners.items():
        if key in anchored or owner is None:
            continue
        chat = next(
            (c for c in chats.values() if (c['channel'], c['external_id']) == key[:2]),
            None,
        )
        if chat is not None:
            sources.append(
                dict(owner)
                | {
                    'conversation_id': chat['id'],
                    'event_id': None,
                    'agent_run_id': None,
                    'context': {},
                    'kind': 'external_push',
                    'agent': None,
                    'expires_at': None,
                },
            )
    for source in sorted(sources, key=lambda s: (s['created_at'], s['id'])):
        chat = chats[source['conversation_id']]
        external = source['external_message_id']
        key = (chat['channel'], chat['external_id'], external)
        owner = owners.get(key)
        context = source['context'] if isinstance(source['context'], dict) else {}
        run = runs.get(source['agent_run_id'] or _uuid(context.get('run')))
        interaction = interactions.get(
            source['interaction_id'] or (owner['interaction_id'] if owner else None),
        )
        mapping = mappings.get(key)
        event = events.get(mapping['event_id'] if mapping else source['event_id'])
        placeholder = external.startswith(('push:', 'interaction:'))
        if event is None and not active(run, interaction, now):
            continue
        if placeholder and (
            interaction is None or not active(None, interaction, now)
        ):
            continue
        if event is None:
            binding = (interaction or run or {}).get('conversation_id')
            candidates = sorted(
                (c for c in conversations if c['chat_id'] == chat['id']),
                key=lambda c: (c['started_at'], c['id']),
            )
            segment = (
                next((c for c in candidates if c['id'] == binding), None)
                or next(
                    (
                        c
                        for c in candidates
                        if c['ended_at'] is not None
                        and source['created_at'] <= c['ended_at']
                    ),
                    None,
                )
                or next((c for c in candidates if c['ended_at'] is None), None)
            )
            if segment is None:
                raise RuntimeError(
                    f'No conversation for legacy delivery {source["id"]}',
                )
            seq = connection.execute(
                sa.text(
                    'UPDATE conversation SET last_seq = last_seq + 1 WHERE id = :id RETURNING last_seq',
                ),
                {'id': segment['id']},
            ).scalar_one()
            identifier = uuid4()
            connection.execute(
                sa.text(
                    "INSERT INTO conversation_event (id,conversation_id,seq,kind,author,body,occurred_at,agent_run_id,interaction_id) VALUES (:id,:conversation,:seq,'notice','system',cast(:body AS jsonb),:now,:run,:interaction)",
                ),
                {
                    'id': identifier,
                    'conversation': segment['id'],
                    'seq': seq,
                    'body': json.dumps(
                        {
                            'code': 'legacy_delivery',
                            'non_replay': True,
                            'outbox_migration': revision,
                        },
                    ),
                    'now': source['created_at'],
                    'run': run['id']
                    if run and run['conversation_id'] == segment['id']
                    else None,
                    'interaction': interaction['id']
                    if interaction and interaction['conversation_id'] == segment['id']
                    else None,
                },
            )
            event = {'id': identifier, 'body': {}, 'conversation_id': segment['id']}
            events[identifier] = event
        content = (
            owner['content'] if owner and isinstance(owner['content'], dict) else {}
        )
        event_body = event['body'] if isinstance(event['body'], dict) else {}
        payload: dict[str, Any] = dict(content) | {
            'text': content.get('text')
            or event_body.get('text')
            or (interaction['prompt'] if interaction else ''),
        }
        delivery: dict[str, Any] = {
            'operation': 'message',
            'payload': payload,
            'target_part': 0,
            'kind': source['kind'],
            'agent': source['agent'],
            'context': context | ({'run': str(run['id'])} if run else {}),
            'legacy': True,
            'owner_ambiguous': key in owner_groups and owner is None,
            'anchor_event_id': str(source['event_id']) if source['event_id'] else None,
            'api_key': owner['api_key'] if owner else None,
            'interaction_id': str(interaction['id']) if interaction else None,
            'interaction_ids': [str(i) for i in owner['interaction_ids']]
            if owner
            else [],
            'closed_label': owner['closed_label'] if owner else None,
            'deleted': owner['deleted'] if owner else False,
            'expires_at': source['expires_at'].isoformat()
            if source['expires_at']
            else None,
        }
        if interaction:
            options = (
                interaction['options']
                if isinstance(interaction['options'], dict)
                else {}
            )
            choices = options.get('choices', [])
            links = options.get('links', [])
            payload['actions'] = (
                [
                    {
                        'label': choice['label'],
                        'kind': 'decision',
                        'value': f'i:{interaction["id"].hex}:{index}',
                    }
                    for index, choice in enumerate(choices)
                    if isinstance(choice, dict) and isinstance(choice.get('label'), str)
                ]
                + (links if isinstance(links, list) else [])
                + [
                    action
                    for action in content.get('actions', [])
                    if isinstance(action, dict) and action.get('kind') == 'copy'
                ]
            )
            delivery['payload']['expires_at'] = interaction['expires_at'].isoformat()
        if mapping is not None:
            connection.execute(
                sa.text(
                    'UPDATE conversation_event_message SET delivery = cast(:delivery AS jsonb) WHERE id = :id',
                ),
                {'delivery': json.dumps(delivery), 'id': mapping['id']},
            )
            continue
        part = connection.execute(
            sa.text(
                'SELECT coalesce(max(part), -1) + 1 FROM conversation_event_message WHERE event_id = :event',
            ),
            {'event': event['id']},
        ).scalar_one()
        delivery['outbox_migration'] = revision
        connection.execute(
            sa.text(
                "INSERT INTO conversation_event_message (id,event_id,part,direction,channel,external_chat_id,external_message_id,status,sent_at,delivery) VALUES (:id,:event,:part,'out',:channel,:chat,:external,:status,:sent,cast(:delivery AS jsonb))",
            ),
            {
                'id': uuid4(),
                'event': event['id'],
                'part': part,
                'channel': chat['channel'],
                'chat': chat['external_id'],
                'external': None if placeholder else external,
                'status': 'pending' if placeholder else 'sent',
                'sent': None if placeholder else source['created_at'],
                'delivery': json.dumps(delivery),
            },
        )
    connection.execute(
        sa.text(
            "UPDATE message_push SET status = 'failed', outbox_migration = :revision WHERE status = 'pending'",
        ),
        {'revision': revision},
    )


_TRACKED = (
    'conversation',
    'conversation_event',
    'conversation_event_blob',
    'conversation_event_message',
    'conversation_session',
    'message_push',
)
_ACCOUNT_CHANGES = (
    (
        'INSERT',
        'NEW TABLE AS new_accounts',
        'EXISTS (SELECT 1 FROM new_accounts WHERE locale IS NOT NULL OR time_zone IS NOT NULL)',
    ),
    (
        'DELETE',
        'OLD TABLE AS old_accounts',
        'EXISTS (SELECT 1 FROM old_accounts WHERE locale IS NOT NULL OR time_zone IS NOT NULL)',
    ),
    (
        'UPDATE',
        'OLD TABLE AS old_accounts NEW TABLE AS new_accounts',
        'EXISTS (SELECT 1 FROM new_accounts n FULL JOIN old_accounts o USING (id) WHERE n.locale IS DISTINCT FROM o.locale OR n.time_zone IS DISTINCT FROM o.time_zone)',
    ),
)


def _track() -> None:
    op.execute("""
        CREATE FUNCTION conversation_event_store_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE public.conversation_event_store_meta SET dirty = true WHERE NOT dirty;
            RETURN NULL;
        END $$
    """)
    for table in _TRACKED:
        op.execute(
            f'CREATE TRIGGER event_store_dirty AFTER INSERT OR UPDATE OR DELETE ON public.{table} FOR EACH STATEMENT EXECUTE FUNCTION conversation_event_store_dirty()',
        )
    for action, aliases, condition in _ACCOUNT_CHANGES:
        name = f'conversation_event_store_account_{action.lower()}'
        statement = f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF {condition} THEN
                    UPDATE public.conversation_event_store_meta SET dirty = true WHERE NOT dirty;
                END IF;
                RETURN NULL;
            END $$
        """  # noqa: S608
        op.execute(statement)
        op.execute(
            f'CREATE TRIGGER {name} AFTER {action} ON public.identity_account REFERENCING {aliases} FOR EACH STATEMENT EXECUTE FUNCTION {name}()',
        )


def _untrack() -> None:
    for table in _TRACKED:
        op.execute(f'DROP TRIGGER event_store_dirty ON public.{table}')
    op.execute('DROP FUNCTION public.conversation_event_store_dirty()')
    for action, _, _ in _ACCOUNT_CHANGES:
        name = f'conversation_event_store_account_{action.lower()}'
        op.execute(f'DROP TRIGGER {name} ON public.identity_account')
        op.execute(f'DROP FUNCTION public.{name}()')


def upgrade() -> None:
    connection = op.get_bind()
    op.execute(
        'LOCK TABLE public.conversation, public.conversation_turn, public.conversation_part, '
        'public.conversation_anchor, public.conversation_session, public.message_owner, '
        'public.message_push, public.identity_account, public.agent_run, public.agent_run_attempt, '
        'public.agent_run_executor, public.interaction, public.trigger_schedule, '
        'public.trigger_webhook, public.trigger_callback IN ACCESS EXCLUSIVE MODE',
    )
    # 1. Executor selection & model columns
    op.add_column(
        'agent_run_attempt',
        sa.Column('executor_position', sa.Integer(), nullable=True),
        schema='public',
    )
    op.execute("""
        UPDATE public.agent_run_attempt AS attempt
        SET executor_position = choice.position
        FROM public.agent_run_executor AS choice
        WHERE choice.agent_run_id = attempt.agent_run_id
          AND choice.executor = attempt.executor
    """)
    op.alter_column(
        'agent_run_attempt',
        'executor_position',
        nullable=False,
        schema='public',
    )
    op.drop_constraint(
        'uq_agent_run_executor_agent_run_id_executor',
        'agent_run_executor',
        type_='unique',
        schema='public',
    )
    op.add_column(
        'agent_run_executor',
        sa.Column('model', sa.Text(), nullable=True),
        schema='public',
    )
    op.add_column(
        'trigger_schedule',
        sa.Column('model', sa.Text(), nullable=True),
        schema='public',
    )
    op.add_column(
        'agent_run',
        sa.Column('input_through_seq', sa.BigInteger(), nullable=True),
        schema='public',
    )
    op.create_check_constraint(
        'ck_agent_run_input_through_seq_nonnegative',
        'agent_run',
        'input_through_seq IS NULL OR input_through_seq >= 0',
        schema='public',
    )
    # 2. Rename pre-event conversation table to chat & rename constraints/columns
    for column in _TURN_POINTERS:
        op.drop_constraint(
            f'fk_conversation_{column}_conversation_turn',
            'conversation',
            type_='foreignkey',
            schema='public',
        )
    op.rename_table('conversation', 'chat', schema='public')
    op.alter_column('chat', 'chat_id', new_column_name='external_id', schema='public')
    op.rename_table(
        'conversation_session',
        'legacy_conversation_session',
        schema='public',
    )
    for table in _CHATS:
        op.alter_column(
            table,
            'conversation_id',
            new_column_name='chat_id',
            schema='public',
        )
    for table, old, new in _RENAMES:
        op.execute(f'ALTER TABLE public.{table} RENAME CONSTRAINT {old} TO {new}')
    op.execute(
        'ALTER INDEX public.ix_conversation_session_conversation_id RENAME TO ix_legacy_conversation_session_conversation_id',
    )
    for table in _CHAT_INDEXES:
        op.execute(
            f'ALTER INDEX public.ix_{table}_conversation_id RENAME TO ix_{table}_chat_id',
        )
    # 3. Identity locale settings
    op.add_column(
        'identity_account',
        sa.Column('locale', sa.Text(), nullable=True),
        schema='public',
    )
    op.add_column(
        'identity_account',
        sa.Column('time_zone', sa.Text(), nullable=True),
        schema='public',
    )
    op.create_check_constraint(
        op.f('ck_identity_account_locale_known'),
        'identity_account',
        "locale IN ('zh-TW', 'zh-CN', 'en', 'ja', 'ko')",
        schema='public',
    )
    # 4. Create event-log and outbox tables + all indexes
    for statement in (*_TABLE_SQL, *_INDEX_SQL):
        op.execute(statement)
    for table in _OWNERS:
        op.add_column(
            table,
            sa.Column('conversation_id', sa.Uuid(), nullable=True),
            schema='public',
        )
        op.create_foreign_key(
            op.f(f'fk_{table}_conversation_id_conversation'),
            table,
            'conversation',
            ['conversation_id'],
            ['id'],
            ondelete='CASCADE',
        )
        op.create_foreign_key(
            f'fk_{table}_conversation_binding',
            table,
            'conversation',
            ['chat_id', 'conversation_id'],
            ['chat_id', 'id'],
            ondelete='CASCADE',
        )
    op.add_column(
        'conversation_anchor',
        sa.Column('event_id', sa.Uuid(), nullable=True),
        schema='public',
    )
    op.create_foreign_key(
        op.f('fk_conversation_anchor_event_id_conversation_event'),
        'conversation_anchor',
        'conversation_event',
        ['event_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.add_column(
        'message_push',
        sa.Column('outbox_migration', sa.Text(), nullable=True),
        schema='public',
    )
    op.drop_constraint('ck_message_push_status', 'message_push', type_='check')
    op.create_check_constraint(
        'ck_message_push_status',
        'message_push',
        "status IN ('pending', 'sent', 'failed')",
    )
    # 5. Backfill event store, bindings, executor sessions & outbox
    _backfill_events(connection)
    _backfill_bindings_and_sessions(connection)
    _backfill_outbox(connection)
    # 6. Archive legacy pre-event tables
    for table in _LEGACY_TABLES:
        op.rename_table(table, f'legacy_{table}', schema='public')
    # 7. Track runtime writes so downgrade refuses to discard them
    _insert(
        connection,
        'conversation_event_store_meta',
        {'id': uuid4(), 'dirty': False},
    )
    _track()


def downgrade() -> None:
    connection = op.get_bind()
    tracked = ', '.join(f'public.{table}' for table in (*_TRACKED, 'identity_account'))
    op.execute(
        f'LOCK TABLE {tracked}, public.conversation_event_store_meta IN ACCESS EXCLUSIVE MODE',
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.conversation_event_store_meta WHERE dirty) THEN
                RAISE EXCEPTION 'Event store, delivery or locale/time_zone changed after the upgrade; legacy tables may not represent these changes. An operator must deliberately clear dirty to allow downgrade.';
            END IF;
        END $$;
    """)
    _untrack()
    op.execute(
        sa.text("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM public.agent_run_executor
                GROUP BY agent_run_id, executor HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Downgrade would discard executor choices; a run lists one executor twice';
            END IF;
        END $$;
    """),
    )
    for table in reversed(_LEGACY_TABLES):
        op.rename_table(f'legacy_{table}', table, schema='public')
    connection.execute(
        sa.text(
            "UPDATE message_push SET status = 'pending' WHERE outbox_migration = :revision",
        ),
        {'revision': revision},
    )
    op.drop_constraint('ck_message_push_status', 'message_push', type_='check')
    op.create_check_constraint(
        'ck_message_push_status',
        'message_push',
        "status IN ('pending', 'sent')",
    )
    op.drop_column('message_push', 'outbox_migration', schema='public')
    op.drop_constraint(
        op.f('fk_conversation_anchor_event_id_conversation_event'),
        'conversation_anchor',
        type_='foreignkey',
    )
    op.drop_column('conversation_anchor', 'event_id', schema='public')
    for table in reversed(_OWNERS):
        op.drop_constraint(
            f'fk_{table}_conversation_binding',
            table,
            type_='foreignkey',
        )
        op.drop_constraint(
            op.f(f'fk_{table}_conversation_id_conversation'),
            table,
            type_='foreignkey',
        )
        op.drop_column(table, 'conversation_id', schema='public')
    op.drop_index('ix_agent_run_runner_queued', table_name='agent_run')
    op.drop_index('ix_interaction_pending_expires_at', table_name='interaction')
    for table in (
        'conversation_event_message',
        'conversation_event_blob',
        'conversation_event',
        'conversation_session',
        'conversation',
        'conversation_event_store_meta',
    ):
        op.drop_table(table, schema='public')
    op.drop_constraint(
        op.f('ck_identity_account_locale_known'),
        'identity_account',
        schema='public',
        type_='check',
    )
    op.drop_column('identity_account', 'time_zone', schema='public')
    op.drop_column('identity_account', 'locale', schema='public')
    for table in _CHAT_INDEXES:
        op.execute(
            f'ALTER INDEX public.ix_{table}_chat_id RENAME TO ix_{table}_conversation_id',
        )
    op.execute(
        'ALTER INDEX public.ix_legacy_conversation_session_conversation_id RENAME TO ix_conversation_session_conversation_id',
    )
    for table, old, new in reversed(_RENAMES):
        op.execute(f'ALTER TABLE public.{table} RENAME CONSTRAINT {new} TO {old}')
    for table in reversed(_CHATS):
        op.alter_column(
            table,
            'chat_id',
            new_column_name='conversation_id',
            schema='public',
        )
    op.rename_table(
        'legacy_conversation_session',
        'conversation_session',
        schema='public',
    )
    op.alter_column('chat', 'external_id', new_column_name='chat_id', schema='public')
    op.rename_table('chat', 'conversation', schema='public')
    for column in _TURN_POINTERS:
        op.create_foreign_key(
            f'fk_conversation_{column}_conversation_turn',
            'conversation',
            'conversation_turn',
            [column],
            ['id'],
            ondelete='SET NULL',
        )
    op.drop_constraint(
        'ck_agent_run_input_through_seq_nonnegative',
        'agent_run',
        type_='check',
        schema='public',
    )
    op.drop_column('agent_run', 'input_through_seq', schema='public')
    op.create_unique_constraint(
        'uq_agent_run_executor_agent_run_id_executor',
        'agent_run_executor',
        ['agent_run_id', 'executor'],
        schema='public',
    )
    op.drop_column('agent_run_attempt', 'executor_position', schema='public')
    op.drop_column('trigger_schedule', 'model', schema='public')
    op.drop_column('agent_run_executor', 'model', schema='public')
