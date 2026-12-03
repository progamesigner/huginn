import os

import pytest
from pydantic import SecretStr

from app.features.tools.browser.sessions import BrowserSessions
from app.features.tools.browser.tool import BrowserParams, BrowserTool

_ENDPOINT = os.environ.get('HUGINN_TEST_BROWSER_ENDPOINT', '')


@pytest.mark.integration
@pytest.mark.skipif(not _ENDPOINT, reason='HUGINN_TEST_BROWSER_ENDPOINT is not set')
async def test_a_live_browser_reads_isolates_and_refuses_private_addresses() -> None:
    sessions = BrowserSessions()

    def tool(chat: str) -> BrowserTool:
        return BrowserTool(
            sessions,
            SecretStr(_ENDPOINT),
            ('telegram', chat, 'scout'),
            timeout=20,
            idle=600,
            max_chars=2_000,
        )

    first, second = tool('1'), tool('2')
    try:
        opened = await first.run(
            BrowserParams(action='open', url='https://example.com'),
        )
        refused = await second.run(
            BrowserParams(
                action='open',
                url='http://169.254.169.254/latest/meta-data/',
            ),
        )
        missing = await first.run(BrowserParams(action='click', ref=99))
        still = await first.run(BrowserParams(action='read'))
    finally:
        await sessions.dispose()

    assert 'Title: Example Domain' in opened
    assert refused.endswith('is not a public http or https address.')
    assert missing == 'No element [99] on this page; call elements again.'
    assert still.startswith('URL: https://example.com/')
