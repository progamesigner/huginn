import logging
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import override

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
    handler.addFilter(_OPAQUE_FILTER)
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


_OPAQUE_LOGS = ContextVar[tuple[str, ...]]('opaque_log_prefixes', default=())


class _OpaqueLogFilter(logging.Filter):
    @override
    def filter(self, record: logging.LogRecord) -> bool:
        if any(
            record.name == name or record.name.startswith(name + '.')
            for name in _OPAQUE_LOGS.get()
        ):
            record.msg = 'Remote SDK event; payload omitted'
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


_OPAQUE_FILTER = _OpaqueLogFilter()


@contextmanager
def opaque_logs(prefixes: tuple[str, ...]) -> Generator[None]:
    """Hide vendor payloads only in this task and its children, preserving other callers."""
    token = _OPAQUE_LOGS.set(prefixes)
    try:
        yield
    finally:
        _OPAQUE_LOGS.reset(token)


# NOTE: for a library whose own log lines would hold credentials or message content
def create_muted_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.disabled = True
    return logger
