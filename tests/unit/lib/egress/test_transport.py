import pytest
from httpx2 import AsyncClient, MockTransport, Request, Response

from lib.egress import PinnedHTTPTransport, is_public


@pytest.mark.parametrize(
    'address',
    [
        '64:ff9b::a9fe:a9fe',
        '64:ff9b::a00:1',
        '::10.0.0.1',
        '127.0.0.1',
        '169.254.169.254',
        '10.96.0.1',
        '::ffff:127.0.0.1',
    ],
)
def test_nonpublic_embedded_addresses_are_blocked(address: str) -> None:
    assert not is_public(address)


async def test_rebinding_never_sends_credentials() -> None:
    answers = ['93.184.216.34']
    requests = []

    async def resolver(host: str, port: int) -> tuple[str, ...]:
        assert host == 'mcp.example'
        assert port == 443
        return tuple(answers)

    def respond(request: Request) -> Response:
        requests.append(request)
        return Response(200)

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'https://mcp.example/mcp',
            resolver=resolver,
            transport=MockTransport(respond),
        ),
        trust_env=False,
    ) as client:
        await client.get(
            'https://mcp.example/mcp',
            headers={'Authorization': 'sentinel'},
        )
        answers[:] = ['127.0.0.1']
        with pytest.raises(ValueError, match='address'):
            await client.get(
                'https://mcp.example/mcp',
                headers={'Authorization': 'sentinel'},
            )
    assert len(requests) == 1
    assert requests[0].url.host == '93.184.216.34'
    assert requests[0].headers['host'] == 'mcp.example'
    assert requests[0].extensions['sni_hostname'] == 'mcp.example'


async def test_mixed_dns_answers_are_rejected_before_transport() -> None:
    async def resolver(host: str, port: int) -> tuple[str, ...]:
        return ('93.184.216.34', '10.0.0.1')

    def respond(request: Request) -> Response:
        pytest.fail('transport must not receive credentials')

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'https://mcp.example/mcp',
            resolver=resolver,
            transport=MockTransport(respond),
        ),
    ) as client:
        with pytest.raises(ValueError, match='address'):
            await client.get('https://mcp.example/mcp')


async def test_private_exception_and_redirect_blocking() -> None:
    async def resolver(host: str, port: int) -> tuple[str, ...]:
        return ('10.0.0.1',)

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'http://mcp.example/mcp',
            allow_http=True,
            allow_private=True,
            resolver=resolver,
            transport=MockTransport(
                lambda _: Response(307, headers={'Location': 'http://other/mcp'}),
            ),
        ),
        follow_redirects=True,
    ) as client:
        with pytest.raises(ValueError, match='redirect'):
            await client.get('http://mcp.example/mcp')
        with pytest.raises(ValueError, match='origin'):
            await client.get('http://mcp.example:8080/mcp')


async def test_connection_failure_tries_the_next_checked_address() -> None:
    from httpx2 import ConnectError

    seen = []

    async def resolver(host: str, port: int) -> tuple[str, ...]:
        return ('2606:4700::1111', '93.184.216.34')

    def respond(request: Request) -> Response:
        seen.append((request.url.host, request.extensions['timeout']))
        if len(seen) == 1:
            raise ConnectError('no route')
        return Response(200)

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'https://mcp.example/mcp',
            resolver=resolver,
            transport=MockTransport(respond),
        ),
        timeout=1,
    ) as client:
        assert (await client.get('https://mcp.example/mcp')).status_code == 200
    assert [host for host, _ in seen] == ['2606:4700::1111', '93.184.216.34']
    assert seen[1][1]['connect'] <= seen[0][1]['connect']


async def test_failure_after_sending_a_request_is_never_retried() -> None:
    from httpx2 import ReadError

    seen = []

    async def resolver(host: str, port: int) -> tuple[str, ...]:
        return ('2606:4700::1111', '93.184.216.34')

    def respond(request: Request) -> Response:
        seen.append(request.url.host)
        raise ReadError('response lost')

    async with AsyncClient(
        transport=PinnedHTTPTransport(
            'https://mcp.example/mcp',
            resolver=resolver,
            transport=MockTransport(respond),
        ),
    ) as client:
        with pytest.raises(ReadError):
            await client.post('https://mcp.example/mcp', content='do once')
    assert seen == ['2606:4700::1111']
