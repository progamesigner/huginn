import httpx2
import pytest

from app.features.tools.fetch.addresses import is_public
from app.features.tools.fetch.config import FetchToolConfig
from app.features.tools.fetch.pages import html_to_text
from app.features.tools.fetch.tool import FetchParams, FetchTool, build_fetch
from tests.helpers.http import MockHTTP

_PUBLIC = '93.184.216.34'
_PAGE = """<!doctype html><html><head><title> Taipei  Weather </title>
<style>body{}</style><script>alert(1)</script></head><body>
<nav><a href="/home">Home</a></nav>
<main><h1>Today</h1><p>Sunny,
  31°C. See <a href="/week">the week</a>.</p>
<ul><li>Morning: clear</li><li>Night: rain</li></ul>
<pre>  indented
code</pre></main><footer>© site</footer></body></html>"""


async def _resolver(host: str, _port: int) -> tuple[str, ...]:
    return {'internal.test': ('10.0.0.5',)}.get(host, (_PUBLIC,))


def _tool(http: MockHTTP, max_chars: int = 40_000) -> FetchTool:
    return FetchTool(
        http.manager(),
        timeout=5,
        max_bytes=1_000_000,
        max_chars=max_chars,
        resolver=_resolver,
    )


async def _fetch(tool: FetchTool, url: str) -> str:
    return await tool.run(FetchParams(url=url))


def test_pages_keep_readable_text_and_absolute_links() -> None:
    title, text = html_to_text(_PAGE, 'https://weather.test/taipei')

    assert title == 'Taipei Weather'
    assert text == (
        '# Today\n\n'
        'Sunny, 31°C. See [the week](https://weather.test/week).\n\n'
        '- Morning: clear\n- Night: rain\n\n'
        '  indented\ncode'
    )


@pytest.mark.parametrize(
    ('address', 'public'),
    [
        (_PUBLIC, True),
        ('2606:4700::1111', True),
        ('127.0.0.1', False),
        ('10.0.0.1', False),
        ('172.16.0.1', False),
        ('192.168.1.1', False),
        ('169.254.169.254', False),
        ('100.64.0.1', False),
        ('0.1.2.3', False),
        ('::1', False),
        ('::ffff:10.0.0.1', False),
        ('64:ff9b::a9fe:a9fe', False),
        ('64:ff9b::a00:1', False),
        ('::10.0.0.1', False),
        ('fe80::1%eth0', False),
        ('fd00::1', False),
    ],
)
def test_only_global_addresses_are_public(address: str, public: bool) -> None:
    assert is_public(address) is public


async def test_fetch_returns_the_page_as_text() -> None:
    http = MockHTTP()
    http.get('https://weather.test/taipei').mock(
        httpx2.Response(200, html=_PAGE),
    )

    result = await _fetch(_tool(http), 'https://weather.test/taipei')

    assert result.startswith(
        'URL: https://weather.test/taipei\nTitle: Taipei Weather\n\n# Today',
    )
    assert 'alert' not in result
    assert 'Home' not in result


async def test_fetch_follows_redirects_but_never_into_private_addresses() -> None:
    http = MockHTTP()
    http.get('https://short.test/a').mock(
        httpx2.Response(302, headers={'location': 'https://weather.test/taipei'}),
    )
    http.get('https://weather.test/taipei').mock(
        httpx2.Response(301, headers={'location': 'http://internal.test/admin'}),
    )
    internal = http.get('http://internal.test/admin')

    result = await _fetch(_tool(http), 'https://short.test/a')

    assert result == 'internal.test is not a public address.'
    assert not internal.called


@pytest.mark.parametrize(
    'url',
    ['file:///etc/passwd', 'ftp://weather.test/x', 'weather.test/taipei'],
)
async def test_fetch_refuses_other_schemes(url: str) -> None:
    result = await _fetch(_tool(MockHTTP()), url)

    assert result.startswith('Only http and https addresses can be fetched')


async def test_fetch_reports_errors_and_binary_bodies_as_answers() -> None:
    http = MockHTTP()
    http.get('https://weather.test/missing').mock(httpx2.Response(404))
    http.get('https://weather.test/map.png').mock(
        httpx2.Response(200, content=b'\x89PNG', headers={'content-type': 'image/png'}),
    )
    tool = _tool(http)

    assert (
        await _fetch(tool, 'https://weather.test/missing')
        == 'https://weather.test/missing answered 404 Not Found.'
    )
    assert (await _fetch(tool, 'https://weather.test/map.png')).startswith(
        'https://weather.test/map.png is image/png, not text.',
    )


async def test_fetch_marks_text_it_had_to_cut() -> None:
    http = MockHTTP()
    http.get('https://weather.test/raw.txt').mock(
        httpx2.Response(200, text='x' * 100),
    )

    result = await _fetch(_tool(http, max_chars=10), 'https://weather.test/raw.txt')

    assert result == (
        'URL: https://weather.test/raw.txt\n\nxxxxxxxxxx\n\n'
        '[truncated: the page is longer than this]'
    )


def test_build_fetch_reads_its_limits_from_config() -> None:
    config = FetchToolConfig.model_validate({'kind': 'fetch', 'max_chars': 100})

    tool = build_fetch(MockHTTP().manager(), config)

    assert (tool.max_chars, tool.timeout) == (100, 20.0)


def test_fetch_uses_the_shared_address_policy() -> None:
    from lib.egress import is_public as shared

    assert is_public is shared
