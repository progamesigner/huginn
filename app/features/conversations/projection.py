from collections.abc import Mapping, Sequence
from uuid import UUID

from pydantic import JsonValue

from .entities import PUSHED_AGENT, Part, Turn
from .events import Event


def is_boundary(event: Event) -> bool:
    return event.kind == 'trigger' or (
        event.author == 'user' and event.kind in ('message', 'answer')
    )


def service_text(api_key: str | None, body: dict[str, JsonValue]) -> str:
    text = body.get('text')
    if (
        'context' not in body
        and 'sensitive' not in body
        and isinstance(text, str)
        and text.startswith('[Pushed by ')
    ):
        return text
    context = body.get('context')
    job = context.get('job') if isinstance(context, dict) else None
    label = f'{api_key} · job={job}' if isinstance(job, str) else api_key
    prefix = f'[Pushed by {label}]'
    return prefix if body.get('sensitive') else f'{prefix}\n{text or ""}'


def event_turn(event: Event, rendered_text: str | None = None) -> Turn:
    body = dict(event.body) if isinstance(event.body, dict) else {}
    role = None
    if event.author == 'user' and event.kind in ('message', 'answer'):
        role = 'user'
    elif (event.author in ('agent', 'service') and event.kind == 'message') or (
        event.kind == 'card' and event.author == 'service'
    ):
        role = 'assistant'
    elif event.kind == 'trigger':
        role = 'user'
    if role == 'assistant' and event.author == 'service':
        body['text'] = service_text(event.api_key, body)
    if rendered_text is not None:
        body['text'] = rendered_text
    media = body.get('media_kind', 'text')
    return Turn(
        id=event.id,
        seq=event.seq,
        boundary=is_boundary(event),
        agent=event.agent or PUSHED_AGENT,
        created_at=event.occurred_at,
        parts=()
        if role is None
        else (
            Part(
                role=role,
                kind=media if isinstance(media, str) else 'text',
                payload=body,
            ),
        ),
    )


def routing_turns(
    events: Sequence[Event],
    texts: Mapping[UUID, str | None] | None = None,
) -> tuple[Turn, ...]:
    turns = list[Turn]()
    for event in events:
        if texts is not None and event.id in texts and texts[event.id] is None:
            continue
        projected = event_turn(
            event,
            texts.get(event.id) if texts is not None else None,
        )
        if is_boundary(event):
            turns.append(projected)
        elif turns and projected.parts:
            prior = turns[-1]
            turns[-1] = prior.model_copy(
                update={
                    'parts': (*prior.parts, *projected.parts),
                    'agent': event.agent or prior.agent,
                },
            )
    return tuple(turns)
