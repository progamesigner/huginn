import re
from datetime import timedelta
from urllib.parse import quote
from uuid import UUID

from starlette.types import Message

from app.contracts.auth import ApiClient
from app.contracts.channels import ATTACHMENT_LIMITS
from app.core.channels import conversation_channel
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.entities import Blob
from lib.observability import Logger
from lib.result import Err, Ok, Result
from lib.router import Request, Response, UploadFile

from .attachments import AttachmentError, Received, classify
from .exceptions import (
    AttachmentTooLargeError,
    BlobNotFoundError,
    InvalidAttachmentError,
)
from .schemas import UploadedBlob

_FILE_LIMIT = max(ATTACHMENT_LIMITS.values())
# NOTE: room for the multipart boundaries and headers around the file itself
_UPLOAD_LIMIT = _FILE_LIMIT + 64 * 1024
_FALLBACK_NAME = 'download'
_UNSAFE_NAME = re.compile(r'[^A-Za-z0-9._-]+')
_CONTROL = re.compile(r'[\x00-\x1f\x7f/\\]+')


def disposition(name: str | None) -> str:
    cleaned = _CONTROL.sub('_', name or '').strip(' .') or _FALLBACK_NAME
    plain = _UNSAFE_NAME.sub('_', cleaned).strip('_')
    if not plain.strip('.'):
        plain = _FALLBACK_NAME
    elif plain.startswith('.'):
        plain = _FALLBACK_NAME + plain
    return (
        f'attachment; filename="{plain}"; filename*=UTF-8\'\'{quote(cleaned, safe="")}'
    )


# Stop oversized chunked bodies before the multipart parser spools them to disk.
def capped(request: Request, limit: int) -> Request:
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get('body', b''))
        if received > limit:
            raise AttachmentTooLargeError(f'uploads are limited to {_FILE_LIMIT} bytes')
        return message

    return Request(request.scope, receive)


class BlobHTTP:
    def __init__(
        self,
        blobs: BlobServiceContract,
        uploads: timedelta,
        *,
        logger: Logger,
    ) -> None:
        self.blobs, self.uploads, self.logger = blobs, uploads, logger

    async def save(
        self,
        client: ApiClient,
        data: bytes,
        name: str | None,
    ) -> Result[Blob, AttachmentError]:
        received = classify(data, name)
        if not isinstance(received, Received):
            return Err(received)

        blob = await self.blobs.save(
            received.mime,
            data,
            kind=received.kind,
            ttl=self.uploads,
        )
        await self.blobs.grant(blob.id, conversation_channel(client), filename=name)
        self.logger.info('Stored an upload of %d bytes as %s', blob.size, blob.id)
        return Ok(blob.model_copy(update={'filename': name}))

    # Missing and forbidden blobs share a response to avoid disclosing their existence.
    async def fetch(
        self,
        client: ApiClient,
        blob: str,
    ) -> Result[Blob, BlobNotFoundError]:
        missing = Err(BlobNotFoundError(f'no blob {blob!r} for this key'))
        try:
            id_ = UUID(blob)
        except ValueError:
            return missing

        grant = await self.blobs.granted(id_, conversation_channel(client))
        if grant is None:
            return missing

        found = await self.blobs.load(id_)
        if found is None or found.data is None:
            return missing

        return Ok(found.model_copy(update={'filename': grant.filename}))

    async def upload(self, request: Request, client: ApiClient) -> UploadedBlob:
        declared = request.headers.get('content-length')
        if (
            declared is not None
            and declared.isdigit()
            and int(declared) > _UPLOAD_LIMIT
        ):
            raise AttachmentTooLargeError(f'uploads are limited to {_FILE_LIMIT} bytes')

        body = capped(request, _UPLOAD_LIMIT)
        async with body.form(max_files=1, max_fields=1) as form:
            file = form.get('file')
            if not isinstance(file, UploadFile):
                raise InvalidAttachmentError('send the file as multipart field "file"')

            data = await file.read(_FILE_LIMIT + 1)
            name = file.filename

        if len(data) > _FILE_LIMIT:
            raise AttachmentTooLargeError(f'uploads are limited to {_FILE_LIMIT} bytes')

        blob = (await self.save(client, data, name)).unwrap()
        return UploadedBlob(
            id=str(blob.id),
            kind=blob.kind,
            mime=blob.mime,
            size=blob.size,
            name=blob.filename,
        )

    async def download(self, blob: str, client: ApiClient) -> Response:
        found = (await self.fetch(client, blob)).unwrap()
        return Response(
            content=found.data,
            media_type=found.mime,
            headers={
                'Content-Disposition': disposition(found.filename),
                'Cache-Control': 'private, no-store',
                'X-Content-Type-Options': 'nosniff',
            },
        )
