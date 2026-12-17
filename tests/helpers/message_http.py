from app.features.auth.config import ApiKeyConfig
from tests.helpers.http_api import api_key


def bound_key() -> ApiKeyConfig:
    return ApiKeyConfig.model_validate(
        {
            **api_key().model_dump(),
            'messages': {'channel': 'assistant', 'chat': '123'},
        },
    )
