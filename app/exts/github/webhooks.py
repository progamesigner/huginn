from pydantic import BaseModel, ConfigDict, Field


class Repository(BaseModel):
    model_config = ConfigDict(extra='ignore', frozen=True, hide_input_in_errors=True)

    full_name: str


class Push(BaseModel):
    model_config = ConfigDict(extra='ignore', frozen=True, hide_input_in_errors=True)

    repository: Repository
    ref: str = Field(min_length=1, max_length=1024)
    before: str = Field(pattern=r'^[0-9a-f]{40}$')
    after: str = Field(pattern=r'^[0-9a-f]{40}$')


def push_facts(body: bytes, repository: str) -> dict[str, str] | None:
    push = Push.model_validate_json(body)
    if push.repository.full_name.casefold() != repository.casefold():
        return None
    return {
        'repository': repository,
        'ref': push.ref,
        'before': push.before,
        'after': push.after,
    }
