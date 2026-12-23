import logging
from uuid import uuid4

import pytest
import structlog

from lib.observability import configure_logging, opaque_logs


@pytest.mark.parametrize('name', ['mcp', 'httpcore2'])
def test_late_logger_is_filtered_on_root_handler(
    name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    try:
        configure_logging(develop=True)
        with opaque_logs(('mcp', 'httpcore2')):
            logger = logging.getLogger(f'{name}.late_{uuid4().hex}')
            logger.debug('DYNAMIC_SENTINEL')
        logger.warning('STATIC_SENTINEL')
        output = capsys.readouterr().err
        assert 'DYNAMIC_SENTINEL' not in output
        assert 'STATIC_SENTINEL' in output
    finally:
        logging.getLogger().handlers = []
        structlog.reset_defaults()


def test_main_muted_logger_stays_disabled_next_to_opaque_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lib.observability import create_muted_logger

    try:
        configure_logging(develop=True)
        muted = create_muted_logger(f'mcp.muted_{uuid4().hex}')
        with opaque_logs(('mcp', 'httpcore2')):
            muted.error('MUTED_SENTINEL')
        muted.error('MUTED_SENTINEL')
        assert muted.disabled
        assert 'MUTED_SENTINEL' not in capsys.readouterr().err
        logging.getLogger('ordinary').warning('ordinary log')
        assert 'ordinary log' in capsys.readouterr().err
    finally:
        logging.getLogger().handlers = []
        structlog.reset_defaults()
