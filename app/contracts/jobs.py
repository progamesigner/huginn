from typing import Annotated

from pydantic import Field

# NOTE: <machine>/<harness>/<account>; the machine is the runner that may claim it
EXECUTOR_PATTERN = r'^([a-z0-9-]+)/[a-z0-9-]+/[a-z0-9._-]+$'

type Executor = Annotated[str, Field(pattern=EXECUTOR_PATTERN)]
