from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import sentry_sdk
import tomli
from loguru import logger

from embed_fixer.core.config import settings

if TYPE_CHECKING:
    from collections.abc import Coroutine


def remove_html_tags(input_string: str) -> str:
    # Use a regex pattern to remove HTML tags
    return re.sub(r"<[^>]*>", "", input_string)


def extract_urls(text: str) -> list[tuple[str, bool]]:
    spoiler_pattern = r"\|\|(https?://[^\s|]+)\|\|"
    regular_pattern = r"(?<!\$)(?<!<)(https?://[^\s>]+)(?!>)"

    spoiler_urls = [(match, True) for match in re.findall(spoiler_pattern, text)]

    text_without_spoilers = re.sub(spoiler_pattern, "", text)
    regular_urls = [(match, False) for match in re.findall(regular_pattern, text_without_spoilers)]

    return spoiler_urls + regular_urls


def get_filesize(fp: io.BufferedIOBase) -> int:
    original_pos = fp.tell()
    fp.seek(0, io.SEEK_END)
    size = fp.tell()
    fp.seek(original_pos)
    return size


# Query params that identify content (rather than track shares) and must survive cleaning
KEEP_QUERY_PARAMS: Final[dict[str, set[str]]] = {
    "youtube.com": {"v"},
    "xiaohongshu.com": {"xsec_token"},
    "rednote.com": {"xsec_token"},
}

# HoYoLAB event links carry params for shared event items and referrals back to the sharer
KEEP_ALL_QUERY_PARAMS_DOMAINS: Final[tuple[str, ...]] = ("hoyolab.com", "hoyo.link")


def remove_query_params(url: str) -> str:
    if any(domain_in_url(url, domain) for domain in KEEP_ALL_QUERY_PARAMS_DOMAINS):
        return url

    parsed_url = urlparse(url)

    query = ""
    for domain, keep in KEEP_QUERY_PARAMS.items():
        if domain_in_url(url, domain):
            query = urlencode([(k, v) for k, v in parse_qsl(parsed_url.query) if k in keep])
            break

    return urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            parsed_url.params,
            query,
            parsed_url.fragment,
        )
    )


def domain_in_url(url: str, domain: str) -> bool:
    parsed_url = urlparse(url)
    return parsed_url.netloc == domain or parsed_url.netloc.endswith(f".{domain}")


def hoyolab_mobile_to_desktop_url(url: str) -> str:
    # Mobile HoYoLAB routes live in the fragment (#/article/<id>), which browsers never send
    # to servers, so fix services can only work with the desktop path form.
    parsed_url = urlparse(url)
    if not domain_in_url(url, "m.hoyolab.com") or not parsed_url.fragment.startswith("/"):
        return url

    route = urlparse(parsed_url.fragment)
    return urlunparse(
        parsed_url._replace(
            netloc="www.hoyolab.com", path=route.path, query=route.query, fragment=""
        )
    )


def replace_domain(url: str, old_domain: str, new_domain: str) -> str:
    parsed_url = urlparse(url)
    if domain_in_url(url, old_domain):
        new_url = parsed_url._replace(netloc=new_domain)
        return urlunparse(new_url)

    return url


def append_path_to_url(url: str, path: str) -> str:
    parsed_url = urlparse(url)
    new_path = parsed_url.path.rstrip("/") + "/" + path.lstrip("/")
    new_url = parsed_url._replace(path=new_path)
    return urlunparse(new_url)


_tasks_set: set[asyncio.Task[Any] | asyncio.Future[Any]] = set()


def wrap_task_factory() -> None:
    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()

    def new_factory(
        loop: asyncio.AbstractEventLoop, coro: Coroutine, **kwargs: Any
    ) -> asyncio.Task[Any] | asyncio.Future[Any]:
        if original_factory is not None:
            t = original_factory(loop, coro, **kwargs)
        else:
            t = asyncio.Task(coro, loop=loop, **kwargs)
        _tasks_set.add(t)
        t.add_done_callback(_tasks_set.discard)
        return t

    loop.set_task_factory(new_factory)


def get_project_version() -> str:
    """Parse version from pyproject.toml."""
    try:
        with Path("pyproject.toml").open("rb") as f:
            pyproject_data = tomli.load(f)
            version = pyproject_data.get("project", {}).get("version", "unknown")
            if version != "unknown":
                return f"v{version}"
            return version
    except (FileNotFoundError, tomli.TOMLDecodeError):
        return "unknown"


def capture_exception(e: Exception) -> None:
    if settings.sentry_dsn is not None:
        logger.warning(f"Capturing exception: {e}")
        sentry_sdk.capture_exception(e)
    else:
        logger.exception(f"Exception occurred: {e}")


def sanitize_username(username: str) -> str:
    return re.sub(r"(?i)discord", "discorɗ", username)


def unsanitize_username(username: str) -> str:
    return re.sub(r"(?i)discorɗ", "discord", username)
