import hashlib
import hmac
import json
from typing import Annotated
from uuid import UUID, uuid5

from pydantic import ValidationError

from app.core.config.registry import HuginnConfig
from app.core.dependencies import Provide
from app.core.exceptions import (
    InvalidRequestError,
    NotFoundError,
    PayloadTooLargeError,
    UnauthorizedError,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.router import Depends, Request, Response, Router
from lib.temporal import ClockContract

from .config import TRIGGERS, GenericTriggerConfig, GitHubTriggerConfig
from .repositories.deliveries import DeliveryRepository
from .repositories.github import push_prompt

router = Router()
_MAX_BODY = 25 * 1024 * 1024
_GENERIC_NAMESPACE = UUID('7f4a21c8-5d19-4c02-9a3e-12b0e4f8c6a1')


def _bearer(request: Request) -> str:
    raw = request.headers.get('authorization', '')
    scheme, _, credential = raw.partition(' ')
    return credential.strip() if scheme.lower() == 'bearer' else ''


def _generic_prompt(body: bytes) -> str:
    text = body.decode('utf-8', errors='replace').strip()
    if not text:
        raise InvalidRequestError('Trigger payload must not be empty')
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        prompt = parsed.get('prompt')
        if isinstance(prompt, str) and prompt.strip():
            cleaned = str(prompt).strip()
            context = parsed.get('context')
            if context is not None:
                return (
                    f'{cleaned}\n\nContext:\n{json.dumps(context, ensure_ascii=False)}'
                )
            return cleaned
        return json.dumps(parsed, ensure_ascii=False)
    return text


@router.post('/webhooks/github/{name}', status_code=202)
async def github(
    name: str,
    request: Request,
    config: Annotated[HuginnConfig, Depends(Provide(HuginnConfig))],
) -> Response:
    target = config.section(TRIGGERS).root.get(name)
    if not isinstance(target, GitHubTriggerConfig):
        raise NotFoundError('Webhook or trigger not found')
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise PayloadTooLargeError('Payload is too large')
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


@router.post('/v1/triggers/{name}', status_code=202)
async def generic_trigger(
    name: str,
    request: Request,
    config: Annotated[HuginnConfig, Depends(Provide(HuginnConfig))],
) -> Response:
    target = config.section(TRIGGERS).root.get(name)
    if not isinstance(target, GenericTriggerConfig):
        raise NotFoundError('Webhook or trigger not found')
    expected = target.token.get_secret_value().encode()
    presented = _bearer(request).encode()
    if not presented or not hmac.compare_digest(presented, expected):
        raise UnauthorizedError('Invalid trigger bearer token')
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise PayloadTooLargeError('Payload is too large')
        body.extend(chunk)
    prompt = _generic_prompt(bytes(body))
    idempotency = request.headers.get('idempotency-key', '').strip()
    guid = Provide(GUIDContract)(request)
    delivery = (
        uuid5(_GENERIC_NAMESPACE, f'{name}:{idempotency}')
        if idempotency
        else guid.generate()
    )
    async with Provide(DatabaseContract)(request).transaction() as session:
        await DeliveryRepository(session).accept(
            guid.generate(),
            name,
            delivery,
            hashlib.sha256(body).hexdigest(),
            target,
            prompt,
            Provide(ClockContract)(request).now(),
        )
    return Response(status_code=202)


@router.post('/v1/webhooks/{webhook_id}', status_code=202)
async def anonymous_webhook(
    webhook_id: UUID,
    request: Request,
) -> Response:
    token = (
        request.headers.get('x-webhook-token')
        or request.query_params.get('token')
        or _bearer(request)
    ).strip()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise PayloadTooLargeError('Payload is too large')
        body.extend(chunk)
    prompt = _generic_prompt(bytes(body))
    idempotency = request.headers.get('idempotency-key', '').strip()
    guid = Provide(GUIDContract)(request)
    delivery = (
        uuid5(_GENERIC_NAMESPACE, f'webhook:{webhook_id}:{idempotency}')
        if idempotency
        else guid.generate()
    )
    async with Provide(DatabaseContract)(request).transaction() as session:
        outcome = await DeliveryRepository(session).accept_webhook(
            guid.generate(),
            webhook_id,
            token,
            delivery,
            hashlib.sha256(body).hexdigest(),
            prompt,
            Provide(ClockContract)(request).now(),
        )
    if outcome == 'unauthorized':
        raise UnauthorizedError('Invalid webhook token')
    if outcome != 'accepted':
        raise NotFoundError('Webhook or trigger not found')
    return Response(status_code=202)


@router.post('/v1/callbacks/{token}', status_code=202)
async def dynamic_callback(
    token: str,
    request: Request,
) -> Response:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise PayloadTooLargeError('Payload is too large')
        body.extend(chunk)
    prompt = _generic_prompt(bytes(body))
    idempotency = request.headers.get('idempotency-key', '').strip()
    guid = Provide(GUIDContract)(request)
    delivery = (
        uuid5(_GENERIC_NAMESPACE, f'callback:{idempotency}')
        if idempotency
        else guid.generate()
    )
    async with Provide(DatabaseContract)(request).transaction() as session:
        outcome = await DeliveryRepository(session).accept_callback(
            guid.generate(),
            token,
            delivery,
            hashlib.sha256(body).hexdigest(),
            prompt,
            Provide(ClockContract)(request).now(),
        )
    if outcome != 'accepted':
        raise NotFoundError('Webhook or trigger not found')
    return Response(status_code=202)
