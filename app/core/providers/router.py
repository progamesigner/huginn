from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import override

from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware

from app.core.exceptions import AppError
from app.core.middleware import RequestContextMiddleware
from app.core.renderers import (
    render_app_error,
    render_http_error,
    render_unexpected_error,
    render_validation_error,
)
from app.core.settings import HuginnSettings
from lib.container import ContainerContract, ProviderContract
from lib.router import RequestValidationError, RouterContract, RouterManager

from .logging import LoggingProvider
from .settings import SettingsProvider


class RouterProvider(ProviderContract):
    dependencies = (SettingsProvider, LoggingProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        settings = container.resolve(HuginnSettings)
        develop = settings.running_in_mode('dev')

        @asynccontextmanager
        async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
            app.state.container = container
            async with container:
                yield

        manager = RouterManager(
            debug=False,
            docs=develop,
            exception_handlers={
                AppError: render_app_error,
                HTTPException: render_http_error,
                RequestValidationError: render_validation_error,
                Exception: render_unexpected_error,
            },
            lifespan=lifespan,
            middlewares=[
                Middleware(RequestContextMiddleware, excludes=settings.untraced_paths),
            ],
        )
        container.bind(RouterContract, instance=manager)
