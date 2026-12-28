from uuid import UUID

from app.contracts.channels import ReplyArtifact
from app.contracts.runs import RunClaim
from app.features.agents.entities import TranscriptExecution
from app.features.conversations.tool_events import tool_drafts
from lib.llm import ToolCallSegment, ToolResultSegment


def test_tool_events_bound_utf8_and_keep_artifacts_as_blob_references() -> None:
    execution = TranscriptExecution(
        conversation_id=UUID(int=1),
        first_seq=1,
        claim=RunClaim(run=UUID(int=2), number=1),
    )
    calls = (ToolCallSegment(id='call', name='fetch', arguments='中' * 30000),)
    draft = tool_drafts(execution, 'scout', calls, None, ())[0]
    assert draft.agent_run_id == execution.run_id
    assert draft.body['truncated'] is True
    assert draft.body['original_bytes'] == 90000
    assert draft.body['arguments'] == '中' * (65536 // 3)
    artifact = ReplyArtifact(
        kind='document',
        mime='application/pdf',
        size=100000,
        data=b'pdf',
        blob=str(UUID(int=3)),
    )
    result = tool_drafts(
        execution,
        'scout',
        calls,
        (ToolResultSegment(tool_call_id='call', content='中' * 30000, error=True),),
        ((artifact,),),
    )[0]
    assert result.kind == 'tool_result'
    assert result.body['error'] is True
    assert result.body['result'] == '中' * (65536 // 3)
    assert result.body['attachments'] == [{'purpose': 'artifact', 'position': 0}]
    assert result.blob_ids == (UUID(int=3),)
