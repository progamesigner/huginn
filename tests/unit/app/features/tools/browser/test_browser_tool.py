import pytest

from app.features.agents.entities import TurnScope
from app.features.tools.browser.config import BrowserToolConfig
from app.features.tools.browser.sessions import BrowserSessions
from app.features.tools.browser.tool import build_browser


async def _resolver(host: str, _port: int) -> tuple[str, ...]:
    return {
        'internal.test': ('10.0.0.5',),
        'mixed.test': ('93.184.216.34', '10.0.0.5'),
    }.get(
        host,
        ('93.184.216.34',),
    )


@pytest.mark.parametrize(
    ('url', 'allowed'),
    [
        ('https://weather.test/', True),
        ('wss://weather.test/socket', True),
        ('data:text/html,<p>x</p>', True),
        ('http://internal.test/admin', False),
        ('https://mixed.test/', False),
        ('file:///etc/passwd', False),
        ('chrome://settings', False),
    ],
)
async def test_the_guard_lets_only_public_web_traffic_through(
    url: str,
    allowed: bool,
) -> None:
    assert await BrowserSessions(resolver=_resolver).allowed(url) is allowed


def test_each_conversation_gets_its_own_browser_session() -> None:
    config = BrowserToolConfig.model_validate(
        {'kind': 'browser', 'endpoint': 'ws://browser.test?token=t'},
    )
    scope = TurnScope(actor='u', agent='scout', channel='telegram', chat='42')

    tool = build_browser(BrowserSessions(), config, scope)

    assert tool.key == ('telegram', '42', '', 'scout')
    assert (tool.timeout, tool.idle, tool.max_chars) == (30.0, 600.0, 20_000)
