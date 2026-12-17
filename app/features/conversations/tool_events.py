from collections.abc import Sequence
from uuid import UUID

from app.contracts.channels import ReplyArtifact
from app.features.agents.entities import TranscriptExecution
from lib.llm import ToolCallSegment, ToolResultSegment

from .events import EventDraft

_TOOL_BODY_LIMIT = 64 * 1024


def _bounded(text: str) -> tuple[str, bool, int]:
    encoded = text.encode('utf-8')
    return (
        encoded[:_TOOL_BODY_LIMIT].decode('utf-8', errors='ignore'),
        len(encoded) > _TOOL_BODY_LIMIT,
        len(encoded),
    )


def tool_drafts(
    execution: TranscriptExecution,
    agent: str,
    calls: tuple[ToolCallSegment, ...],
    results: tuple[ToolResultSegment, ...] | None,
    artifacts: Sequence[Sequence[ReplyArtifact]],
) -> list[EventDraft]:
    drafts = []
    if results is not None and len(results) != len(calls):
        raise ValueError('Every call must have a terminal result')
    for index, call in enumerate(calls):
        result = results[index] if results is not None else None
        if result is not None and result.tool_call_id != call.id:
            raise ValueError('Tool results must follow call order')
        text, truncated, size = _bounded(result.content if result else call.arguments)
        body = {
            'call_id': call.id,
            'name': call.name,
            'result' if result else 'arguments': text,
            'truncated': truncated,
            'original_bytes': size,
        }
        blobs = (
            tuple(dict.fromkeys(UUID(artifact.blob) for artifact in artifacts[index]))
            if result and artifacts
            else ()
        )
        if result is not None:
            body['error'] = result.error
            body['attachments'] = [
                {'purpose': 'artifact', 'position': position}
                for position in range(len(blobs))
            ]
        drafts.append(
            EventDraft.model_validate(
                {
                    'kind': 'tool_result' if result else 'tool_call',
                    'author': 'agent',
                    'agent': agent,
                    'agent_run_id': execution.run_id,
                    'interaction_id': execution.interaction_id,
                    'trigger_schedule_id': execution.trigger_schedule_id,
                    'body': body,
                    'blob_ids': blobs,
                },
            ),
        )
    return drafts
