import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from pydantic import JsonValue

from .exceptions import InvalidRequestError


@dataclass(frozen=True)
class Cursor:
    resource: str
    scope: dict[str, JsonValue]

    def _digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.scope, sort_keys=True, separators=(',', ':')).encode(),
        ).hexdigest()

    def encode(self, after: JsonValue) -> str:
        body = {
            'v': 1,
            'resource': self.resource,
            'scope': self._digest(),
            'after': after,
        }
        return (
            base64.urlsafe_b64encode(
                json.dumps(body, separators=(',', ':')).encode(),
            )
            .decode()
            .rstrip('=')
        )

    def decode(self, token: str) -> JsonValue:
        try:
            if not 1 <= len(token) <= 2048:
                raise ValueError
            decoded = base64.b64decode(
                token + '=' * (-len(token) % 4),
                altchars=b'-_',
                validate=True,
            )
            body = json.loads(decoded)
            if (
                not isinstance(body, dict)
                or set(body) != {'v', 'resource', 'scope', 'after'}
                or type(body['v']) is not int
                or body['v'] != 1
                or body['resource'] != self.resource
                or body['scope'] != self._digest()
            ):
                raise ValueError
            return cast(JsonValue, body['after'])
        except (ValueError, binascii.Error, UnicodeError, RecursionError) as error:
            raise InvalidRequestError('Invalid cursor') from error

    def decode_time_uuid(self, token: str) -> tuple[datetime, UUID]:
        after = self.decode(token)
        try:
            if not isinstance(after, list) or len(after) != 2:
                raise ValueError
            stamp, identifier = (
                datetime.fromisoformat(str(after[0])),
                UUID(str(after[1])),
            )
            if stamp.tzinfo is None:
                raise ValueError
            return stamp, identifier
        except ValueError as error:
            raise InvalidRequestError('Invalid cursor') from error
