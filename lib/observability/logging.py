import logging
import sys
from collections.abc import Sequence

import structlog
from structlog.stdlib import BoundLogger as Logger

from .redaction import RedactingFormatter


def configure_logging(
    *,
    develop: bool,
    capture: Sequence[str] = (),
    silence: Sequence[str] = (),
) -> None:
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        # NOTE: injected loggers keep the printf-style calls the stdlib ones made
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt='iso', utc=True),
    ]

    if develop:
        renderer = structlog.dev.ConsoleRenderer(
            exception_formatter=structlog.dev.plain_traceback,
        )
    else:
        processors.append(structlog.processors.format_exc_info)
        renderer = structlog.processors.JSONRenderer()

    structlog.configure(
        processors=[
            *processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=Logger,
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        RedactingFormatter(
            foreign_pre_chain=processors,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                renderer,
            ],
        ),
    )

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.DEBUG if develop else logging.INFO)

    for name in capture:
        captured = logging.getLogger(name)
        captured.handlers = []
        captured.propagate = True

    for name in silence:
        silenced = logging.getLogger(name)
        silenced.handlers = []
        silenced.propagate = False


def create_logger(name: str) -> Logger:
    return structlog.stdlib.get_logger(name)


# NOTE: for a library whose own log lines would hold credentials or message content
def create_muted_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.disabled = True
    return logger
