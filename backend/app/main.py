"""FastAPI application factory and ASGI entry point."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.kernel.auth import JWTTokenDecoder
from app.kernel.config.registry import ConfigRegistry
from app.kernel.config.settings import Settings
from app.kernel.context import ModuleContext, ServiceRegistry
from app.kernel.contracts.auth import TokenDecoder
from app.kernel.db.database import Database
from app.kernel.events import EventBus
from app.kernel.http.errors import install_exception_handlers
from app.kernel.http.middleware import RequestContextMiddleware
from app.kernel.http.router import router as kernel_router
from app.kernel.registry import ModuleRegistry

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    registry: ModuleRegistry | None = None,
    db: Database | None = None,
    config: ConfigRegistry | None = None,
    token_decoder: TokenDecoder | None = None,
) -> FastAPI:
    """Build the application.

    Parameters are injectable so tests can use an isolated SQLite file, a fake
    registry or a deterministic token decoder. Calling with no arguments is the
    production wiring.
    """

    settings = settings or Settings()
    registry = registry or ModuleRegistry()
    database = db or Database(settings.database_url)
    config_registry = config or ConfigRegistry()
    events = EventBus()
    services = ServiceRegistry()
    decoder = token_decoder or JWTTokenDecoder(
        settings.jwt_secret,
        settings.jwt_algorithm,
    )

    module_context = ModuleContext(
        settings=settings,
        db=database,
        config=config_registry,
        events=events,
        services=services,
        module_name="kernel",
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        try:
            await registry.startup(module_context)
            yield
        finally:
            await registry.shutdown()
            await database.dispose()

    application = FastAPI(
        title=settings.app_name,
        version=__version__,
        # prod 关闭交互式文档，避免 API 结构对公网暴露（S5）。
        docs_url=None if settings.is_prod else "/docs",
        redoc_url=None if settings.is_prod else "/redoc",
        openapi_url=None if settings.is_prod else "/openapi.json",
        lifespan=lifespan,
    )

    application.state.settings = settings
    application.state.db = database
    application.state.config = config_registry
    application.state.events = events
    application.state.services = services
    application.state.ctx = module_context
    application.state.context = module_context
    application.state.registry = registry
    application.state.token_decoder = decoder

    install_exception_handlers(application, settings)
    application.include_router(kernel_router, prefix="/api/v1")
    registry.mount(application, prefix="/api/v1")

    application.add_middleware(
        RequestContextMiddleware,
        settings=settings,
        token_decoder=decoder,
    )
    if settings.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Request-Id"],
        )

    logger.debug(
        "应用已构建: modules=%s",
        [module.name for module in registry.modules],
    )
    return application


app = create_app()