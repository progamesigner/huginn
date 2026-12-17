from typing import Annotated

from app.contracts.auth import ApiClient
from app.core.dependencies import Authenticated, Provide
from lib.router import (
    Depends,
    Request,
    Response,
    Router,
)

from .blobs import BlobHTTP
from .schemas import UploadedBlob

router = Router()


@router.post('/v1/blobs', status_code=201)
async def upload(
    request: Request,
    client: Annotated[ApiClient, Depends(Authenticated())],
    blobs: Annotated[BlobHTTP, Depends(Provide(BlobHTTP))],
) -> UploadedBlob:
    return await blobs.upload(request, client)


@router.get('/v1/blobs/{blob}', response_class=Response)
async def blob(
    blob: str,
    client: Annotated[ApiClient, Depends(Authenticated())],
    blobs: Annotated[BlobHTTP, Depends(Provide(BlobHTTP))],
) -> Response:
    return await blobs.download(blob, client)
