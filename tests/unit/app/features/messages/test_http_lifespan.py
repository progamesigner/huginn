from tests.helpers.http_api import StreamingTurns, api_key, asgi_app, make_config


async def test_http_lifespan_starts_with_the_minimal_test_configuration() -> None:
    async with asgi_app(make_config(api_key()), StreamingTurns()) as app:
        assert app.state.container is not None
