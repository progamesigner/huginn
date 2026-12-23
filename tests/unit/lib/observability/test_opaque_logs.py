import asyncio
import logging

import pytest
import structlog

from lib.observability import configure_logging, opaque_logs


async def test_opaque_logs_are_scoped_to_the_calling_task(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logger = logging.getLogger('vendor.remote')
    entered, release = asyncio.Event(), asyncio.Event()

    async def dynamic() -> None:
        with opaque_logs(('vendor',)):
            entered.set()
            await release.wait()
            try:
                raise ValueError('DYNAMIC_SENTINEL')
            except ValueError:
                logger.exception('DYNAMIC_SENTINEL')

    root = logging.getLogger()
    handlers = root.handlers[:]
    try:
        configure_logging(develop=True)
        task = asyncio.create_task(dynamic())
        await entered.wait()
        logger.warning('STATIC_SENTINEL')
        release.set()
        await task
        logger.warning('AFTER_SENTINEL')
        output = capsys.readouterr().err
        assert 'DYNAMIC_SENTINEL' not in output
        assert 'STATIC_SENTINEL' in output
        assert 'AFTER_SENTINEL' in output
        assert 'Remote SDK event; payload omitted' in output
    finally:
        root.handlers = handlers
        structlog.reset_defaults()
