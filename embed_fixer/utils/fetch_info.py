from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING, Any, Final

from dotenv import load_dotenv
from loguru import logger
from pydantic import BaseModel, Field, field_validator

from embed_fixer.core.config import settings
from embed_fixer.utils.misc import remove_html_tags, replace_domain

if TYPE_CHECKING:
    import aiohttp

load_dotenv()

PIXIV_R18_TAG: Final[str] = "R-18"
TWITTER_MEDIA_TYPES = {"photo", "video", "gif"}
KEMONO_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".jpe", ".png", ".webp")
# GIF thumbnails are static, so GIFs need the original file as well
KEMONO_ORIGINAL_EXTENSIONS = (".mp4", ".webm", ".mov", ".gif")


class PostInfoFetcher:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    @staticmethod
    def _extract_pixiv_id(url: str) -> str | None:
        match = re.search(r"pixiv.net(?:/[^/]+)?/artworks/(\d+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _extract_twitter_details(url: str) -> tuple[str, str] | None:
        match = re.search(r"(?:twitter|x).com/([^/]+)/status/(\d+)", url)

        if match:
            return match.group(1), match.group(2)
        return None

    @staticmethod
    def _extract_tweet_photo_index(url: str) -> int | None:
        match = re.search(r"/photo/(\d+)$", url)
        return int(match.group(1)) - 1 if match else None

    @staticmethod
    def _extract_iwara_id(url: str) -> str | None:
        match = re.search(r"iwara.tv/video/([a-zA-Z0-9]+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _extract_b23_slug(url: str) -> str | None:
        match = re.search(r"b23.tv/([\w]+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _extract_bilibili_id(url: str) -> str | None:
        match = re.search(r"bilibili.com/video/([\w]+)", url)
        return match.group(1) if match else None

    async def pixiv(self, url: str) -> PixivArtwork | None:
        artwork_id = self._extract_pixiv_id(url)
        if artwork_id is None:
            return None

        headers = settings.pixiv_headers
        api_url = f"https://www.pixiv.net/ajax/illust/{artwork_id}?lang=jp"

        async with self.session.get(api_url, headers=headers, proxy=settings.proxy_url) as response:
            if response.status != 200:
                logger.warning(
                    f"Failed to fetch Pixiv artwork info for ID {artwork_id}, status code: {response.status}"
                )
                return None

            data = (await response.json()).get("body")
            if data is None:
                return None

        if data.get("illustType") == 2:
            ugoira_url = f"https://www.pixiv.net/ajax/illust/{artwork_id}/ugoira_meta"
            logger.debug(f"Fetching Pixiv ugoira meta from URL: {ugoira_url}")
            async with self.session.get(
                ugoira_url, headers=headers, proxy=settings.proxy_url
            ) as response:
                if response.status != 200:
                    logger.warning(
                        f"Failed to fetch Pixiv ugoira meta for ID {artwork_id}, status code: {response.status}"
                    )
                    return None
                ugoira_body = (await response.json()).get("body")
                if ugoira_body:
                    data["ugoira_meta"] = ugoira_body
        else:
            pages_url = f"https://www.pixiv.net/ajax/illust/{artwork_id}/pages"
            logger.debug(f"Fetching Pixiv artwork pages from URL: {pages_url}")
            async with self.session.get(
                pages_url, headers=headers, proxy=settings.proxy_url
            ) as response:
                if response.status != 200:
                    logger.warning(
                        f"Failed to fetch Pixiv artwork pages for ID {artwork_id}, status code: {response.status}"
                    )
                    return None
                pages_data = (await response.json()).get("body", [])
                data["image_proxy_urls"] = [
                    page.get("urls", {}).get("original", "") for page in pages_data
                ]
                data["image_fallback_urls"] = [
                    page.get("urls", {}).get("regular", "") for page in pages_data
                ]
                logger.debug(f"Extracted image proxy URLs: {data['image_proxy_urls']}")

        return PixivArtwork(**data)

    async def pixiv_is_nsfw(self, url: str) -> bool:
        artwork_info = await self.pixiv(url)
        if artwork_info is None:
            return False
        return PIXIV_R18_TAG in artwork_info.tags

    async def twitter_is_nsfw(self, url: str) -> bool:
        info = await self.twitter(url)
        if info is None:
            return False
        return info.possibly_sensitive

    async def twitter(self, url: str) -> TwitterPost | None:
        ids = self._extract_twitter_details(url)
        logger.debug(f"Extracted Twitter IDs: {ids}")

        if ids is None:
            return None

        handle, tweet_id = ids
        api_url = f"https://api.fxtwitter.com/{handle}/status/{tweet_id}"

        logger.debug(f"Fetching Twitter post from URL: {api_url}")

        async with self.session.get(api_url) as response:
            if response.status != 200:
                return None

            data = await response.json()

        tweet = data.get("tweet")
        if tweet is None:
            return None

        tweet = TwitterPost(**tweet)
        media_index = self._extract_tweet_photo_index(url)
        if media_index is not None and len(tweet.medias) > media_index:
            tweet.medias = [tweet.medias[media_index]]

        return tweet

    async def bluesky(self, url: str) -> BskyPost | None:
        api_url = replace_domain(url, "bsky.app", "bskx.app") + "/json"
        proxy_url = settings.proxy_url

        logger.debug(f"Fetching Bluesky post from URL: {api_url}")
        headers = {"User-Agent": "EmbedFixer/1.0"}

        async with self.session.get(api_url, headers=headers, proxy=proxy_url) as response:
            if response.status != 200:
                return None

            data = await response.json()

        try:
            post = data["thread"]["post"]
        except KeyError:
            return None

        return BskyPost(**post)

    async def kemono(self, url: str) -> list[str]:
        urls: list[str] = []
        api_url = replace_domain(url, "kemono.cr", "kemono.cr/api/v1")

        # Kemono answers 403 to scrapers that ask for JSON and tells them to send this instead
        async with self.session.get(api_url, headers={"Accept": "text/css"}) as resp:
            if resp.status != 200:
                logger.warning(f"Kemono returned {resp.status} for {url}")
                return urls
            # The JSON is labelled text/css as well
            data = await resp.json(content_type=None)

        post = data["post"]
        # The main file is usually repeated in the attachments
        paths = dict.fromkeys(file["path"] for file in (post["file"], *post["attachments"]) if file)
        for path in paths:
            if path.lower().endswith(KEMONO_IMAGE_EXTENSIONS):
                urls.append(f"https://img.kemono.cr/thumbnail/data{path}")
            elif path.lower().endswith(KEMONO_ORIGINAL_EXTENSIONS):
                urls.append(f"https://kemono.cr/data{path}")

        return urls

    async def instagram(self, url: str) -> InstagramPost | None:
        async with self.session.get(
            "https://fxig.seria.moe/api/media", params={"url": url}
        ) as resp:
            if resp.status != 200:
                logger.warning(f"vxinstagram returned {resp.status} for {url}")
                return None
            data = await resp.json()

        return InstagramPost(**data)


class UgoiraFrame(BaseModel):
    file: str
    delay: int  # milliseconds


class UgoiraMeta(BaseModel):
    src: str  # 600x600 ZIP, used as a fallback when the original is too large
    original_src: str = Field(alias="originalSrc")
    mime_type: str
    frames: list[UgoiraFrame]


class PixivArtwork(BaseModel):
    id: int = Field(alias="illustId")
    image_urls: list[str] = Field(alias="image_proxy_urls", default_factory=list)
    # Lower-resolution (1200px "regular") variants, used when the original exceeds the upload limit
    fallback_image_urls: list[str] = Field(alias="image_fallback_urls", default_factory=list)
    title: str
    description: str
    tags: list[str]
    illust_type: int = Field(alias="illustType", default=0)
    ugoira_meta: UgoiraMeta | None = None
    author_name: str = Field(alias="userName")
    author_id: str = Field(alias="userId")
    created_at: datetime.datetime = Field(alias="createDate")

    @field_validator("description", mode="after")
    @classmethod
    def __format_description(cls, v: str) -> str:
        return remove_html_tags(v.replace("  ", "\n"))

    @field_validator("tags", mode="before")
    @classmethod
    def __format_tags(cls, v: dict) -> list[str]:
        return [tag.get("tag", "") for tag in v.get("tags", [])]

    @property
    def author_md(self) -> str:
        return f"[{self.author_name}](<https://www.pixiv.net/users/{self.author_id}>)"

    @property
    def is_ugoira(self) -> bool:
        return self.illust_type == 2


class TwitterPostMedia(BaseModel):
    type: str
    url: str
    width: int
    height: int


class TwitterPostAuthor(BaseModel):
    id: str
    name: str
    handle: str = Field(alias="screen_name")

    avatar_url: str | None = None
    banner_url: str | None = None
    url: str


class TwitterPost(BaseModel):
    medias: list[TwitterPostMedia] = Field(alias="media", default_factory=list)
    author: TwitterPostAuthor
    text: str
    possibly_sensitive: bool = False

    @field_validator("medias", mode="before")
    @classmethod
    def __unnest_medias(cls, v: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        return v.get("all", [])

    @field_validator("medias", mode="after")
    @classmethod
    def __format_medias(cls, v: list[TwitterPostMedia]) -> list[TwitterPostMedia]:
        return [media for media in v if media.type in TWITTER_MEDIA_TYPES]

    @property
    def author_md(self) -> str:
        return f"[{self.author.name} (@{self.author.handle})](<{self.author.url}>)"


class BskyPostAuthor(BaseModel):
    did: str
    handle: str
    name: str | None = Field(alias="displayName", default=None)
    avatar_url: str | None = Field(alias="avatar", default=None)


class BskyPostEmbedImage(BaseModel):
    fullsize: str
    thumbnail: str = Field(alias="thumb")


class BskyPostEmbedExternal(BaseModel):
    uri: str


class BskyPostEmbed(BaseModel):
    images: list[BskyPostEmbedImage] = Field(default_factory=list)
    cid: str | None = None
    external: BskyPostEmbedExternal | None = None


class BskyPostRecord(BaseModel):
    text: str = ""


class BskyPost(BaseModel):
    cid: str
    author: BskyPostAuthor
    embed: BskyPostEmbed | None = None
    record: BskyPostRecord

    @property
    def author_md(self) -> str:
        name = self.author.name or self.author.handle
        return f"[{name} (@{self.author.handle})](<https://bsky.app/profile/{self.author.handle}>)"

    @property
    def video_url(self) -> str | None:
        if self.embed is None or self.embed.cid is None:
            return None

        return f"https://bsky.social/xrpc/com.atproto.sync.getBlob?cid={self.embed.cid}&did={self.author.did}"

    @property
    def media_urls(self) -> list[str]:
        urls: list[str] = []

        if self.embed is None:
            return urls

        # Image
        urls.extend(image.fullsize for image in self.embed.images)

        # Video
        if self.video_url is not None:
            urls.append(self.video_url)

        # External GIF
        if (external := (self.embed.external)) and (uri := external.uri):
            urls.append(uri)

        return urls


class InstagramPostMedia(BaseModel):
    type: str
    url: str


class InstagramPostAuthor(BaseModel):
    username: str
    name: str | None = None


class InstagramPost(BaseModel):
    media: list[InstagramPostMedia]
    caption: str | None = None
    author: InstagramPostAuthor | None = None

    @field_validator("caption", mode="after")
    @classmethod
    def __normalize_newlines(cls, v: str | None) -> str | None:
        # Some older posts use bare \r as line breaks
        return None if v is None else v.replace("\r\n", "\n").replace("\r", "\n")

    @property
    def author_md(self) -> str:
        if self.author is None:
            return ""

        name = self.author.name or self.author.username
        return f"[{name} (@{self.author.username})](<https://www.instagram.com/{self.author.username}/>)"
