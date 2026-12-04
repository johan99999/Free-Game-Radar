import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app import __version__
from app.adapters.http import make_client
from app.adapters.registry import build_adapters
from app.adapters.steam_price import SteamPriceAdapter
from app.api import health, status
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import create_db_engine, create_session_factory, ensure_sqlite_directory
from app.scheduler.jobs import JobContext
from app.scheduler.service import SchedulerService

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    ensure_sqlite_directory(app.state.settings.database_url)
    scheduler: SchedulerService | None = app.state.scheduler
    if scheduler is not None:
        scheduler.start()
    yield
    if scheduler is not None:
        scheduler.shutdown()
    http_client: httpx.Client | None = app.state.http_client
    if http_client is not None:
        http_client.close()
    app.state.engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(title="Free Game Radar", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = create_db_engine(settings.database_url)
    app.state.session_factory = create_session_factory(app.state.engine)
    app.state.scheduler = None
    app.state.http_client = None

    if settings.scheduler_enabled:
        client = make_client(settings.http_timeout_seconds, settings.user_agent)
        ctx = JobContext(
            settings=settings,
            session_factory=app.state.session_factory,
            adapters=build_adapters(client, country=settings.steam_region),
            price_adapter=SteamPriceAdapter(client, country=settings.steam_region),
        )
        app.state.http_client = client
        app.state.scheduler = SchedulerService(ctx)

    app.include_router(health.router)
    app.include_router(status.router)

    logger.info(
        "Free Game Radar %s starting (env=%s, scheduler=%s)",
        __version__,
        settings.app_env,
        "enabled" if settings.scheduler_enabled else "disabled",
    )
    return app


app = create_app()
