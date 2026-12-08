import hashlib
import hmac
from typing import Annotated
from uuid import UUID

from pydantic import ValidationError

from app.core.config.registry import HuginnConfig
from app.core.dependencies import Provide
from app.core.exceptions import InvalidRequestError, UnauthorizedError
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.router import Depends, Request, Response, Router
from lib.temporal import ClockContract

from .config import TRIGGERS, GitHubTriggerConfig
from .repositories.deliveries import DeliveryRepository
from .repositories.github import push_prompt

router = Router()
_MAX_BODY = 25 * 1024 * 1024


@router.post('/notify/github/{name}', status_code=202)
async def github(
    name: str,
    request: Request,
    config: Annotated[HuginnConfig, Depends(Provide(HuginnConfig))],
) -> Response:
    target = config.section(TRIGGERS).root.get(name)
    if not isinstance(target, GitHubTriggerConfig):
        return Response(status_code=404)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            return Response(status_code=413)
        body.extend(chunk)
    digest = hmac.digest(target.secret.get_secret_value().encode(), body, 'sha256')
    signature = request.headers.get('x-hub-signature-256', '').encode()
    if not hmac.compare_digest(signature, b'sha256=' + digest.hex().encode()):
        raise UnauthorizedError('Invalid GitHub webhook signature')
    event = request.headers.get('x-github-event', '')
    if event not in target.events:
        return Response(status_code=204)
    try:
        delivery = UUID(request.headers.get('x-github-delivery', ''))
        prompt = push_prompt(bytes(body), target.repository)
    except (ValueError, ValidationError) as error:
        raise InvalidRequestError('Invalid GitHub push delivery') from error
    if prompt is None:
        return Response(status_code=204)
    async with Provide(DatabaseContract)(request).transaction() as session:
        await DeliveryRepository(session).accept(
            Provide(GUIDContract)(request).generate(),
            name,
            delivery,
            hashlib.sha256(body).hexdigest(),
            target,
            prompt,
            Provide(ClockContract)(request).now(),
        )
    return Response(status_code=202)
