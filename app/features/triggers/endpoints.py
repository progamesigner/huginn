import hashlib
import hmac
import json
from typing import Annotated
from uuid import UUID, uuid5

from pydantic import ValidationError

from app.core.config.llm import parse_model_ref
from app.core.config.registry import HuginnConfig
from app.core.dependencies import Provide
from app.core.exceptions import (
    InternalServerError,
    InvalidRequestError,
    NotFoundError,
    PayloadTooLargeError,
    UnauthorizedError,
)
from lib.database import DatabaseContract
from lib.decision import (
    ChoiceQuestion,
    DecisionContract,
    DecisionError,
    DecisionHTTPError,
    DecisionRef,
    DecisionRequest,
    DecisionResponseError,
    DecisionTransportError,
)
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.router import Depends, Request, Response, Router
from lib.temporal import ClockContract

from .config import (
    TRIGGERS,
    DecisionTriggerConfig,
    GenericTriggerConfig,
    GitHubTriggerConfig,
)
from .exceptions import DecisionUnavailableError
from .repositories.decisions import DecisionRepository
from .repositories.deliveries import DeliveryRepository
from .repositories.github import push_prompt
from .schemas import DecisionPayload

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
    if not isinstance(target, GenericTriggerConfig | DecisionTriggerConfig):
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
    idempotency = request.headers.get('idempotency-key', '').strip()
    if isinstance(target, DecisionTriggerConfig):
        return await _decision_trigger(name, request, target, idempotency, body)
    prompt = _generic_prompt(bytes(body))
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


async def _decision_trigger(
    name: str,
    request: Request,
    target: DecisionTriggerConfig,
    key: str,
    body: bytearray,
) -> Response:
    if not key:
        raise InvalidRequestError('Idempotency-Key is required')
    database = Provide(DatabaseContract)(request)
    async with database.session() as session:
        if await DecisionRepository(session).exists(name, key):
            return Response(status_code=202)
    try:
        payload = DecisionPayload.model_validate_json(body)
    except ValidationError:
        raise InvalidRequestError('Invalid decision trigger payload') from None

    ref = parse_model_ref(target.model)
    client = Provide(DecisionContract)(request).client_for(
        DecisionRef(provider=ref.provider, model=ref.model),
    )
    if client is None:
        raise InternalServerError('Decision model not configured')
    question = ChoiceQuestion(instructions=target.instructions, criteria=target.choices)
    try:
        result = await client.decide(
            DecisionRequest(
                model=ref.model,
                state=payload.context,
                questions={'decision': question},
            ),
        )
        answer = result.answers.get('decision')
        if answer is None or answer.choice not in target.choices:
            raise DecisionResponseError('Invalid decision answer')
    except DecisionError as error:
        reason = type(error).__name__
        if isinstance(error, DecisionHTTPError):
            reason = f'{reason}, status={error.status}'
        Provide(Logger)(request).warning(
            'Decision trigger %s failed (%s)',
            name,
            reason,
        )
        if isinstance(error, DecisionTransportError) or (
            isinstance(error, DecisionHTTPError)
            and (error.status == 429 or 500 <= error.status < 600)
        ):
            raise DecisionUnavailableError('Decision model unavailable') from None
        raise InternalServerError('Decision failed') from None

    async with database.transaction() as session:
        await DecisionRepository(session).save(
            Provide(GUIDContract)(request).generate(),
            name,
            key,
            payload.correlation,
            answer,
            result.model,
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
