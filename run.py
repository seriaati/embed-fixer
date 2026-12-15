from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from typing import TYPE_CHECKING, Any

import discord
import sentry_sdk
from aiohttp_client_cache.backends.redis import RedisBackend, RedisCache
from aiohttp_client_cache.backends.sqlite import SQLiteBackend
from aiohttp_client_cache.session import CachedSession
from discord.ext.commands import CommandNotFound
from loguru import logger
from sentry_sdk.integrations.asyncio import AsyncioIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from embed_fixer.bot import EmbedFixer
from embed_fixer.core.config import settings
from embed_fixer.health import HealthCheckServer
from embed_fixer.utils.logging import InterceptHandler
from embed_fixer.utils.misc import get_project_version, wrap_task_factory

if TYPE_CHECKING:
    from aiohttp import ClientResponse
    from aiohttp_client_cache.backends import ResponseOrKey
    from sentry_sdk.types import Event, Hint

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
}
EXPIRE_AFTER = 600  # seconds


def is_text_response(response: ClientResponse) -> bool:
    # Media downloads share this session; caching a video pickles the whole file into the cache.
    content_type = response.content_type
    return content_type.startswith("text/") or "json" in content_type


class ExpiringRedisCache(RedisCache):
    # aiohttp-client-cache stores every response as a field of one hash and drops an expired one
    # only when the same URL is read again, so links posted once stayed forever (12 GB in prod).
    # Per-field TTLs let Redis drop them itself; HEXPIRE needs Redis 7.4+.
    async def write(self, key: str, item: ResponseOrKey) -> None:
        await super().write(key, item)
        connection = await self.get_connection()
        await connection.hexpire(self.hash_key, EXPIRE_AFTER, key)


class ExpiringRedisBackend(RedisBackend):
    def __init__(self, cache_name: str, address: str, **kwargs: Any) -> None:
        super().__init__(cache_name, address, **kwargs)
        self.responses = ExpiringRedisCache(cache_name, "responses", address=address, **kwargs)
        self.redirects = ExpiringRedisCache(cache_name, "redirects", address=address, **kwargs)


def setup_logger() -> None:
    logger.disable("aiohttp.web_log")
    logger.remove()
    # diagnose=True reprs every local in the traceback (e.g. a cached response holding the whole
    # media body) on the event loop, blocking the gateway heartbeat for 20+ seconds.
    logger.add(sys.stderr, level="INFO" if settings.env == "prod" else "DEBUG", diagnose=False)
    logging.basicConfig(handlers=[InterceptHandler()], level=logging.INFO, force=True)
    logger.add(
        "logs/embed_fixer.log",
        level="DEBUG",
        rotation="1 week",
        retention="2 weeks",
        diagnose=False,
    )


def _is_discord_503(hint: Hint, event: Event) -> bool:
    """Return True if the event is a Discord API 503 Service Unavailable error.

    These are transient upstream failures from Discord and not actionable, so they
    should be dropped instead of cluttering Sentry (e.g. EMBED-FIXER-1W/39/V).
    """
    exc_info = hint.get("exc_info")
    if exc_info is not None and isinstance(exc_info[1], discord.DiscordServerError):
        return exc_info[1].status == 503

    # Fallback for events captured without exc_info (e.g. serialized log records).
    for value in event.get("exception", {}).get("values", []):
        if value.get("type") == "DiscordServerError" and "503" in (value.get("value") or ""):
            return True

    return False


def before_send(event: Event, hint: Hint) -> Event | None:
    if _is_discord_503(hint, event):
        logger.warning("Ignoring Discord API 503 Service Unavailable error.")
        return None
    return event


def setup_sentry() -> None:
    if settings.sentry_dsn is None:
        logger.warning("No Sentry DSN configured, skipping Sentry setup.")
        return

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        integrations=[AsyncioIntegration()],
        disabled_integrations=[LoggingIntegration()],
        environment=settings.env,
        release=get_project_version(),
        enable_logs=True,
        ignore_errors=[CommandNotFound],
        before_send=before_send,
    )


async def main() -> None:
    wrap_task_factory()

    if settings.redis_url is None:
        session = CachedSession(
            cache=SQLiteBackend(expire_after=EXPIRE_AFTER, filter_fn=is_text_response),
            headers=HEADERS,
        )
    else:
        session = CachedSession(
            cache=ExpiringRedisBackend(
                cache_name="embed-fixer",
                address=settings.redis_url,
                expire_after=EXPIRE_AFTER,
                filter_fn=is_text_response,
            ),
            headers=HEADERS,
        )

    async with (
        session,
        EmbedFixer(session=session, env=settings.env) as bot,
        HealthCheckServer(bot),
    ):
        with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
            await bot.start(settings.discord_token)


if __name__ == "__main__":
    discord.VoiceClient.warn_nacl = False
    setup_logger()
    setup_sentry()

    logger.info(f"Starting EmbedFixer {get_project_version()} in {settings.env!r} environment.")

    try:
        import uvloop
    except ImportError:
        asyncio.run(main())
    else:
        uvloop.run(main())
