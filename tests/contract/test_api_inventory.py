import json
import re
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts

from app.core.config.registry import HuginnConfig
from bin.server import build
from lib.router import RouterContract
from tests.helpers.http_api import api_key, make_config

DOCS = frozenset({'/docs', '/redoc', '/openapi.json', '/docs/oauth2-redirect'})
RESHAPED = {
    ('GET', '/v1/models'),
    ('POST', '/v1/events'),
    ('GET', '/v1/events/{identifier}'),
    ('POST', '/v1/events/{identifier}/revisions'),
    ('PUT', '/v1/events/{identifier}/retraction'),
    ('PUT', '/v1/events/{identifier}/reaction'),
    ('DELETE', '/v1/events/{identifier}/reaction'),
    ('GET', '/v1/conversations'),
    ('POST', '/v1/conversations'),
    ('GET', '/v1/conversations/{identifier}'),
    ('PUT', '/v1/conversations/{identifier}/closure'),
    ('PUT', '/v1/conversations/{identifier}/membership'),
    ('GET', '/v1/conversations/{identifier}/agents'),
    ('PUT', '/v1/conversations/{identifier}/agents'),
    ('GET', '/v1/conversations/{identifier}/events'),
    ('PUT', '/v1/interactions/{identifier}/answer'),
    ('PUT', '/v1/interactions/{identifier}/cancellation'),
    ('GET', '/v1/runs/{run}/events'),
    ('POST', '/v1/runs/{run}/steers'),
    ('GET', '/v1/schedules'),
    ('POST', '/v1/schedules'),
    ('PATCH', '/v1/schedules/{identifier}'),
    ('DELETE', '/v1/schedules/{identifier}'),
    ('GET', '/v1/tasks'),
    ('PUT', '/v1/tasks/{task}/cancellation'),
    ('POST', '/webhooks/github/{name}'),
}
UNCHANGED = {
    ('GET', '/healthz'),
    ('GET', '/readyz'),
    ('POST', '/webhooks/telegram'),
    ('GET', '/v1/runs'),
    ('POST', '/v1/runs'),
    ('GET', '/v1/runs/{run}'),
    ('PUT', '/v1/runs/{run}/cancellation'),
    ('POST', '/v1/attempts'),
    ('PUT', '/v1/attempts/{attempt}/lease'),
    ('POST', '/v1/attempts/{attempt}/events'),
    ('GET', '/v1/attempts/{attempt}/blobs/{blob}'),
    ('POST', '/v1/attempts/{attempt}/blobs'),
    ('PUT', '/v1/attempts/{attempt}/result'),
    ('GET', '/v1/worker/mcp'),
    ('HEAD', '/v1/worker/mcp'),
    ('POST', '/v1/worker/mcp'),
    ('DELETE', '/v1/worker/mcp'),
    ('POST', '/v1/blobs'),
    ('GET', '/v1/blobs/{blob}'),
    ('GET', '/v1/identity'),
    ('PATCH', '/v1/identity'),
    ('POST', '/v1/identity/claim'),
    ('POST', '/v1/identity/link'),
    ('POST', '/v1/identity/invite'),
    ('POST', '/v1/interactions'),
    ('GET', '/v1/interactions/{identifier}'),
    ('POST', '/v1/triggers/{name}'),
    ('POST', '/v1/webhooks/{webhook_id}'),
    ('POST', '/v1/callbacks/{token}'),
}


def application() -> FastAPI:
    container = build()
    with container.use(HuginnConfig, make_config(api_key())):
        app = container.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = container
        return app


def inventory(app: FastAPI) -> list[tuple[str, str]]:
    result = []
    for route in iter_route_contexts(app.routes):
        path = route.path
        assert path is not None
        if path in DOCS:
            continue
        assert route.methods
        result.extend((method, path) for method in route.methods)
    return sorted(result)


def test_every_http_route_matches_the_step_seven_map_or_unchanged_inventory() -> None:
    actual = inventory(application())
    assert len(actual) == len(set(actual))
    assert set(actual) == RESHAPED | UNCHANGED
    saved = json.loads(Path(__file__).with_name('routes.json').read_text())
    assert [list(item) for item in actual] == saved


def test_openapi_snapshot_is_deterministic_and_matches_the_route_inventory() -> None:
    snapshot = application().openapi()
    assert snapshot == application().openapi()
    saved = json.loads(Path(__file__).with_name('openapi.json').read_text())
    assert snapshot == saved
    documented = {
        (method.upper(), path)
        for path, methods in snapshot['paths'].items()
        for method in methods
        if method
        in {'get', 'post', 'put', 'patch', 'delete', 'head', 'options', 'trace'}
    }
    assert documented <= RESHAPED | UNCHANGED
    assert (RESHAPED | UNCHANGED) - documented == {
        (method, '/v1/worker/mcp') for method in ('GET', 'HEAD', 'POST', 'DELETE')
    }


@pytest.mark.parametrize('authenticated', [False, True])
@pytest.mark.parametrize(
    ('method', 'path'),
    [
        ('POST', '/v1/chat'),
        ('GET', '/v1/chat/turns/retired/events'),
        ('PUT', '/v1/chat/turns/retired/cancellation'),
        ('POST', '/v1/messages'),
        ('PATCH', '/v1/messages/00000000-0000-0000-0000-000000000001'),
        ('DELETE', '/v1/messages/00000000-0000-0000-0000-000000000001'),
        ('POST', '/v1/interactions/00000000-0000-0000-0000-000000000001/respond'),
        ('POST', '/v1/interactions/00000000-0000-0000-0000-000000000001/cancel'),
        ('POST', '/v1/runs/00000000-0000-0000-0000-000000000001/steer'),
        ('POST', '/notify/github/retired'),
        ('POST', '/openai/v1/chat/completions'),
        ('POST', '/anthropic/v1/messages'),
    ],
)
async def test_retired_http_routes_are_404_problem(
    method: str,
    path: str,
    authenticated: bool,
) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=application()),
        base_url='http://huginn',
    ) as client:
        response = await client.request(
            method,
            path,
            headers={'Authorization': 'Bearer web-key'} if authenticated else {},
        )
    assert response.status_code == 404
    assert response.headers['Content-Type'].startswith('application/problem+json')
    problem = response.json()
    assert problem['status'] == 404
    assert problem['error'] == 'NOT_FOUND'
    assert problem['instance'] == path


def test_readme_endpoints_match_the_openapi_snapshot() -> None:
    readme = Path(__file__).parents[2].joinpath('README.md').read_text()
    snapshot = json.loads(Path(__file__).with_name('openapi.json').read_text())

    def normalized(path: str) -> str:
        return re.sub(r'\{[^}]+\}', '{}', path)

    documented = {
        normalized(path)
        for path in re.findall(
            r'`(?:GET |POST |PUT |PATCH |DELETE )?(/[^`? ]+)(?:\?[^`]*)?`',
            readme,
        )
        if path.startswith(('/v1/', '/webhooks/')) or path in {'/healthz', '/readyz'}
        if path
        not in {
            '/v1/jobs',
            '/v1/worker/mcp',
            '/v1/chat',
            '/v1/chat/turns/*',
            '/v1/messages/*',
        }
    }
    expected = {normalized(path) for path in snapshot['paths']}
    assert documented == expected
