from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)

type NoticeParam = StrictStr | StrictBool | StrictInt | StrictFloat | None


class Notice(BaseModel):
    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra='forbid',
        allow_inf_nan=False,
    )

    code: str = Field(min_length=1)
    params: dict[str, NoticeParam] = Field(default_factory=dict)
    # NOTE: more lines of the same message, each rendered from a code of its own
    lines: tuple[Notice, ...] = ()
