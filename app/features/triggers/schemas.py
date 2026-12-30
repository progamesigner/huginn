from pydantic import JsonValue

from app.core.schema import AppRequest


class DecisionPayload(AppRequest):
    context: dict[str, JsonValue]
    correlation: dict[str, JsonValue]
