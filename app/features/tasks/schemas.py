from uuid import UUID

from app.core.schema import AppResponse, UTCTimestamp
from app.core.targets import TargetRequest

from .entities import TaskCompletion, TaskState, TaskStatus, WaitingReason


class TaskView(AppResponse):
    id: UUID
    target: TargetRequest
    agent: str
    title: str
    goal: str
    done_when: str
    status: TaskStatus
    state: TaskState
    completion: TaskCompletion
    summary: str
    until_at: UTCTimestamp
    next_check_at: UTCTimestamp | None
    closed_at: UTCTimestamp | None
    created_at: UTCTimestamp
    updated_at: UTCTimestamp


class WaitingView(AppResponse):
    reason: WaitingReason
    text: str
    agent: str | None
    expires_at: UTCTimestamp
    task_id: UUID | None
    interaction_id: UUID | None
