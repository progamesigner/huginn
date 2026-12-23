_SHOWN = 5


class WorkflowError(ValueError):
    """Why a workflow cannot start, one problem per field; safe to show the person."""

    def __init__(self, *problems: str) -> None:
        self.problems = problems
        hidden = len(problems) - _SHOWN
        super().__init__(
            '; '.join(
                (*problems[:_SHOWN], *((f'and {hidden} more',) if hidden > 0 else ())),
            ),
        )
