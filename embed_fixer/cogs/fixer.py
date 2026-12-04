from __future__ import annotations

import asyncio
import contextlib
import datetime
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import parse_qs, urlparse, urlunparse

import discord
import emoji
from discord import app_commands
from discord.app_commands import locale_str
from discord.ext import commands, tasks
from loguru import logger
from pydantic import BaseModel, field_validator

from embed_fixer.core.config import settings
from embed_fixer.core.translator import DEFAULT_LANG, translator
from embed_fixer.fixes import DOMAINS, AppendURLFix, DomainId
from embed_fixer.models import FixedMessage, GuildFixMethod, GuildSettings, IgnoreMe, UserSettings
from embed_fixer.settings import FixMode
from embed_fixer.utils.download_media import MediaDownloader
from embed_fixer.utils.fetch_info import PostInfoFetcher
from embed_fixer.utils.misc import (
    append_path_to_url,
    capture_exception,
    domain_in_url,
    extract_urls,
    get_filesize,
    hoyolab_mobile_to_desktop_url,
    remove_query_params,
    replace_domain,
    sanitize_username,
    unsanitize_username,
)
from embed_fixer.utils.sponsors import sponsors

if TYPE_CHECKING:
    from collections.abc import Sequence

    from embed_fixer.bot import EmbedFixer, Interaction
    from embed_fixer.fixes import Domain, FixMethod, ReplaceFix, Website
    from embed_fixer.utils.fetch_info import UgoiraMeta

USERNAME_SUFFIX: Final[str] = " (Embed Fixer)"
ERROR_MSG_DELETE_AFTER: Final[int] = 10
DEFAULT_FILESIZE_LIMIT: Final[int] = 10 * 1024 * 1024  # 10 MB
ROTATE_FIX_EMOJI: Final[str] = "🔄"
FIXED_MESSAGE_RETENTION_DAYS: Final[int] = 90
# FxEmbed and BetterTwitFix, both translate posts when /{lang} is appended to the URL
TRANSLATABLE_FIX_METHOD_IDS: Final[frozenset[int]] = frozenset({1, 2})

type SendType = Literal["webhook", "reply", "resend", "interaction"]


class MockMessage:
    """Mock message object for slash command URL fixing."""

    def __init__(
        self,
        content: str,
        channel: discord.interactions.InteractionChannel,
        guild: discord.Guild | None,
        author: discord.User | discord.Member,
    ) -> None:
        self.id = 0
        self.content = content
        self.channel = channel
        self.guild = guild
        self.author = author
        self.attachments: list[discord.Attachment] = []
        self.tts = False
        self.reference: discord.MessageReference | None = None
        self.webhook_id: int | None = None


class Media(BaseModel):
    url: str
    file: discord.File | None = None

    model_config = {"arbitrary_types_allowed": True}


class PostExtractionResult(BaseModel):
    medias: list[Media]
    content: str
    author_md: str

    @field_validator("author_md", mode="after")
    @classmethod
    def __remove_emojis(cls, v: str) -> str:
        return emoji.replace_emoji(v, "")


class FindFixResult(BaseModel):
    fix_found: bool
    medias: list[Media]
    sauces: list[str]
    content: str
    author_md: str
    urls: list[str]
    nsfw_skipped: bool = False


def _parse_new_domain_parts(new_domain: str) -> tuple[str, str]:
    """Split 'host/path' into (netloc, '/path'), or (netloc, '') if no path."""
    if "/" in new_domain:
        host, path_part = new_domain.split("/", 1)
        return host, "/" + path_part
    return new_domain, ""


def _reverse_parse_fixed_url(url: str) -> tuple[Domain, FixMethod, str] | None:
    """Given a fixed URL from a bot message, return (Domain, FixMethod, original_url).

    Iterates over all DOMAINS/fix_methods and reverses the fix transformation.
    Returns None if the URL doesn't match any known fix.
    """
    parsed = urlparse(url)

    def path_prefix_len(fix: ReplaceFix | AppendURLFix) -> int:
        if isinstance(fix, AppendURLFix):
            _, prefix = _parse_new_domain_parts(fix.domain)
        else:
            _, prefix = _parse_new_domain_parts(fix.new_domain)
        return len(prefix)

    for domain in DOMAINS:
        for fix_method in domain.fix_methods:
            # Check more-specific (longer path prefix) fixes first to avoid ambiguity
            for fix in sorted(fix_method.fixes, key=path_prefix_len, reverse=True):
                if isinstance(fix, AppendURLFix):
                    fix_netloc, fix_path = _parse_new_domain_parts(fix.domain)
                    if parsed.netloc != fix_netloc or parsed.path != fix_path:
                        continue
                    params = parse_qs(parsed.query)
                    if "url" not in params:
                        continue
                    return domain, fix_method, params["url"][0]

                fix_netloc, fix_path_prefix = _parse_new_domain_parts(fix.new_domain)
                if parsed.netloc != fix_netloc:
                    continue
                if fix_path_prefix and not parsed.path.startswith(fix_path_prefix):
                    continue
                original_path = (
                    parsed.path[len(fix_path_prefix) :] if fix_path_prefix else parsed.path
                )
                original_url = urlunparse(
                    parsed._replace(netloc=fix.old_domain, path=original_path or "/")
                )
                return domain, fix_method, original_url

    return None


def _get_next_fix_method(domain: Domain, current_fix_id: int) -> FixMethod | None:
    """Return the next fix method in the domain's list (wrapping). None if only one exists."""
    if len(domain.fix_methods) <= 1:
        return None
    current_idx = next(
        (i for i, m in enumerate(domain.fix_methods) if m.id == current_fix_id), None
    )
    if current_idx is None:
        return None
    return domain.fix_methods[(current_idx + 1) % len(domain.fix_methods)]


def _apply_fix_to_url(original_url: str, fix_method: FixMethod, domain_id: DomainId) -> str | None:
    """Apply a FixMethod to original_url, returning the new fixed URL."""
    for fix in fix_method.fixes:
        if isinstance(fix, AppendURLFix):
            new_url = f"https://{fix.domain}?url={original_url}"
            if domain_id == DomainId.FACEBOOK:
                new_url = new_url.replace("/v/", "/r/")
            return new_url
        if not domain_in_url(original_url, fix.old_domain):
            continue
        return replace_domain(original_url, fix.old_domain, fix.new_domain)
    return None


async def add_reaction_safe(message: discord.Message, emoji: str) -> None:
    try:
        await message.add_reaction(emoji)
    except discord.Forbidden:
        logger.warning(
            f"Failed to add reaction to message {message.id} in channel {message.channel.id}"
        )
    except discord.NotFound:
        pass


async def remove_reaction_safe(
    message: discord.Message, emoji: str, member: discord.Member
) -> None:
    try:
        await message.remove_reaction(emoji, member)
    except discord.Forbidden:
        logger.warning(
            f"Failed to remove reaction from message {message.id} in channel {message.channel.id}"
        )
    except discord.NotFound:
        pass


class FixerCog(commands.Cog):
    def __init__(self, bot: EmbedFixer) -> None:
        self.bot = bot
        self.fetch_info = PostInfoFetcher(self.bot.session)
        self.fix_embed_ctx = app_commands.ContextMenu(
            name=app_commands.locale_str("fix_embed"), callback=self.fix_embed
        )
        self.extract_medias_ctx = app_commands.ContextMenu(
            name=app_commands.locale_str("extract_medias"), callback=self.extract_medias
        )
        # Webhooks this bot sends through, registered before each send so the bot can
        # recognize its own webhook messages even when they don't have the username suffix
        self._own_webhook_ids: set[int] = set()

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.fix_embed_ctx)
        self.bot.tree.add_command(self.extract_medias_ctx)
        self._purge_fixed_message_records.start()

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.fix_embed_ctx.name, type=self.fix_embed_ctx.type)
        self.bot.tree.remove_command(
            self.extract_medias_ctx.name, type=self.extract_medias_ctx.type
        )
        self._purge_fixed_message_records.cancel()

    @tasks.loop(hours=24)
    async def _purge_fixed_message_records(self) -> None:
        cutoff = discord.utils.utcnow() - datetime.timedelta(days=FIXED_MESSAGE_RETENTION_DAYS)
        deleted = await FixedMessage.filter(created_at__lt=cutoff).delete()
        if deleted:
            logger.info(f"Purged {deleted} fixed message records")

    @staticmethod
    def _skip_channel(settings: GuildSettings | None, channel_id: int) -> bool:
        if settings is None:
            return False

        if settings.enable_fix_channels and channel_id not in settings.enable_fix_channels:
            return True

        return channel_id in settings.disable_fix_channels

    async def _nsfw_skip(self, url: str, domain: Domain, *, is_nsfw_channel: bool) -> bool:
        """Skip NSFW domains if the channel is not NSFW."""
        pixiv_skip = (
            domain.id == DomainId.PIXIV
            and not is_nsfw_channel
            and await self.fetch_info.pixiv_is_nsfw(url)
        )
        kemono_skip = domain.id == DomainId.KEMONO and not is_nsfw_channel
        twitter_skip = (
            domain.id == DomainId.TWITTER
            and not is_nsfw_channel
            and await self.fetch_info.twitter_is_nsfw(url)
        )
        return pixiv_skip or kemono_skip or twitter_skip

    @staticmethod
    async def _get_original_author(
        message: discord.Message, guild: discord.Guild
    ) -> discord.Member | None:
        query = unsanitize_username(
            message.author.display_name.removesuffix(USERNAME_SUFFIX)
        ).strip()
        authors = await guild.query_members(query)
        if not authors:
            return None

        return next((a for a in authors if a.display_name == query), None)

    async def _get_fixed_message_author(
        self, message: discord.Message, guild: discord.Guild
    ) -> discord.Member | None:
        """Resolve the original author of a fixed message as a guild member.

        Uses the database record when available, falling back to display name matching
        for messages sent before fixed messages were tracked.
        """
        fixed = await FixedMessage.get_or_none(id=message.id)
        if fixed is not None:
            member = guild.get_member(fixed.author_id)
            if member is None:
                with contextlib.suppress(discord.HTTPException):
                    member = await guild.fetch_member(fixed.author_id)
            return member

        return await self._get_original_author(message, guild)

    @staticmethod
    def _is_fixed_webhook_message(message: discord.Message) -> bool:
        """Whether this message is a fixed message sent through an Embed Fixer webhook."""
        return message.webhook_id is not None and USERNAME_SUFFIX in message.author.display_name

    async def _resolve_fixed_message(self, message: discord.Message) -> tuple[str, int] | None:
        """Recognize a fixed message sent by Embed Fixer and resolve its original author.

        Looks up the fixed message record in the database first, then falls back to
        heuristics for messages sent before fixed messages were tracked: a fixed message
        is either sent through a webhook impersonating the original author, or sent by
        the bot as a reply to the original message.

        Returns:
            The send type of the fixed message and its original author's ID, or `None`
            if the message is not recognized as a fixed message or the author cannot be
            resolved.
        """
        fixed = await FixedMessage.get_or_none(id=message.id)
        if fixed is not None:
            return fixed.send_type, fixed.author_id

        if (guild := message.guild) is None:
            return None

        if self._is_fixed_webhook_message(message):
            author = await self._get_original_author(message, guild)
            if author is None:
                return None
            return "webhook", author.id

        if (
            message.author.id == self.bot.user.id
            and message.reference is not None
            and isinstance(message.reference.resolved, discord.Message)
        ):
            return "reply", message.reference.resolved.author.id

        return None

    @staticmethod
    async def _determine_fix_method(
        settings: GuildSettings | None, domain: Domain
    ) -> FixMethod | None:
        if not domain.fix_methods:
            return None

        guild_fix_method = (
            None
            if settings is None
            else await GuildFixMethod.get_or_none(guild_id=settings.id, domain_id=domain.id)
        )
        if guild_fix_method is None:
            fix_method = domain.default_fix_method
        else:
            fix_method = next(
                (f for f in domain.fix_methods if f.id == guild_fix_method.fix_id), None
            )
            if fix_method is None:
                fix_method = domain.default_fix_method
                asyncio.create_task(guild_fix_method.delete())

        return fix_method

    @staticmethod
    def _get_matching_domain_website(
        settings: GuildSettings | None, clean_url: str
    ) -> tuple[Domain | None, Website | None]:
        domain: Domain | None = None
        website: Website | None = None

        for d in DOMAINS:
            if settings is not None and (
                d.id in settings.disabled_domains
                or (not d.enabled_by_default and d.id not in settings.enabled_domains)
            ):
                continue

            for w in d.websites:
                if w.match(clean_url):
                    domain = d
                    website = w
                    break

                # Break from outer loop
            else:
                continue
            break
        return domain, website

    @staticmethod
    def _apply_translation(url: str, *, translang: str) -> str:
        # See https://github.com/FxEmbed/FxEmbed#translate-posts-xtwitter and
        # https://github.com/dylanpdx/BetterTwitFix/blob/main/translation.py (it ignores
        # languages it doesn't support, so the embed still works untranslated)
        return append_path_to_url(url, f"/{translang}")

    @staticmethod
    def _remove_translation(url: str, *, translang: str) -> str:
        parsed = urlparse(url)
        return urlunparse(parsed._replace(path=parsed.path.removesuffix(f"/{translang}")))

    async def _find_fixes(  # ruff: ignore[complex-structure, too-many-branches, too-many-locals, too-many-statements]
        self,
        message: discord.Message | MockMessage,
        *,
        settings: GuildSettings | None,
        filesize_limit: int,
        extract_media: bool = False,
        is_ctx_menu: bool = False,
    ) -> FindFixResult:
        channel_id = message.channel.id

        fix_found = False
        medias: list[Media] = []
        sauces: list[str] = []
        content = ""
        author_md = ""
        nsfw_skipped = False

        is_nsfw_channel = (
            # DMs, or guilds the bot isn't in (user-installed commands)
            message.guild is None
            # Text or Voice channel is nsfw
            or (
                isinstance(message.channel, (discord.TextChannel, discord.VoiceChannel))
                and message.channel.nsfw
            )
            # Thread's parent is nsfw
            or (
                isinstance(message.channel, discord.Thread)
                and message.channel.parent is not None
                and message.channel.parent.nsfw
            )
        )
        urls = extract_urls(message.content)

        for url, spoilered in urls:
            try:
                clean_url = remove_query_params(hoyolab_mobile_to_desktop_url(url)).replace(
                    "www.", ""
                )
            except ValueError:
                logger.warning(f"Invalid URL found: {url}")
                continue

            domain, website = self._get_matching_domain_website(settings, clean_url)

            if domain is None or website is None:
                continue
            logger.debug(f"Matched domain {domain.id!r} for URL: {clean_url}")

            if await self._nsfw_skip(url, domain, is_nsfw_channel=is_nsfw_channel):
                nsfw_skipped = True
                continue

            if extract_media or (
                settings is not None
                and channel_id in settings.extract_media_channels
                and domain.id.value not in settings.disable_extract_media_domains
            ):
                if not is_ctx_menu and isinstance(message, discord.Message):
                    asyncio.create_task(add_reaction_safe(message, "⌛"))

                spoiler = spoilered or (
                    is_nsfw_channel
                    and (settings is not None and channel_id not in settings.disable_image_spoilers)
                )
                result = await self._extract_post_info(
                    domain.id, url, spoiler=spoiler, filesize_limit=filesize_limit
                )
                medias.extend(
                    Media(url=media.url)
                    if (media.file and get_filesize(media.file.fp) > filesize_limit)
                    else media
                    for media in result.medias
                )
                content, author_md = result.content, result.author_md
                logger.debug(f"Extracted {len(result.medias)} media files from {url}")

                if medias:
                    fix_found = True
                    if spoilered:
                        message.content = message.content.replace(f"||{url}||", "")
                    else:
                        message.content = message.content.replace(url, "")

                    sauces.append(clean_url)
                    continue

            if extract_media:
                continue

            fix_method = await self._determine_fix_method(settings, domain)
            if (
                fix_method is None
                or not fix_method.fixes
                or (website.skip_method_ids and fix_method.id in website.skip_method_ids)
            ):
                logger.debug(f"No valid fix method for domain {domain.id!r} and URL: {clean_url}")
                continue

            for fix in fix_method.fixes:
                if isinstance(fix, AppendURLFix):
                    new_url = f"https://{fix.domain}?url={clean_url}"
                    if domain.id == DomainId.FACEBOOK:
                        # For facebook, replace /v/ with /r/, found by @zzxc.
                        new_url = new_url.replace("/v/", "/r/")
                else:
                    if not domain_in_url(clean_url, fix.old_domain):
                        continue

                    new_url = replace_domain(clean_url, fix.old_domain, fix.new_domain)
                    logger.debug(f"Replaced domain {fix.old_domain} with {fix.new_domain}")

                    if (
                        fix_method.id in TRANSLATABLE_FIX_METHOD_IDS
                        and settings is not None
                        and settings.translate_target_lang
                    ):
                        new_url = self._apply_translation(
                            new_url, translang=settings.translate_target_lang
                        )

                if fix_method.has_ads and (
                    settings is not None and not settings.show_original_link_btn
                ):
                    # If the fix method has ads and the guild hasn't enabled
                    # "Show Original Link Button", recommend enabling it.
                    guild_lang = await translator.get_guild_lang(message.guild)
                    recommend_msg = translator.translate(
                        "recommend_original_link_btn", lang=guild_lang
                    )
                    message.content = f"-# {recommend_msg}\n{message.content}"

                fix_found = True
                message.content = message.content.replace(url, new_url)

                break

        return FindFixResult(
            fix_found=fix_found,
            medias=medias,
            sauces=sauces,
            content=content,
            author_md=author_md,
            urls=[url for url, _ in urls],
            nsfw_skipped=nsfw_skipped,
        )

    async def _extract_post_info(
        self, domain_id: DomainId, url: str, *, spoiler: bool = False, filesize_limit: int
    ) -> PostExtractionResult:
        logger.debug(f"Extracting post info from {url} for domain {domain_id!r}")

        media_urls: list[str] = []
        content = ""
        info = None
        headers = None
        proxy = None
        ugoira_meta: UgoiraMeta | None = None
        fallback_urls: dict[str, str] = {}

        try:
            if domain_id is DomainId.PIXIV:
                info = await self.fetch_info.pixiv(url)
                if info is None:
                    return PostExtractionResult(medias=[], content="", author_md="")

                content = info.description
                media_urls = info.image_urls
                fallback_urls = {
                    original: fallback
                    for original, fallback in zip(
                        info.image_urls, info.fallback_image_urls, strict=False
                    )
                    if fallback
                }
                headers = settings.pixiv_headers
                proxy = settings.proxy_url
                if info.is_ugoira:
                    ugoira_meta = info.ugoira_meta
            elif domain_id is DomainId.TWITTER:
                info = await self.fetch_info.twitter(url)
                content = "" if info is None else info.text
                media_urls = [] if info is None else [media.url for media in info.medias]
            elif domain_id is DomainId.BLUESKY:
                info = await self.fetch_info.bluesky(url)
                content = "" if info is None else info.record.text
                media_urls = [] if info is None else info.media_urls
            elif domain_id is DomainId.KEMONO:
                media_urls = await self.fetch_info.kemono(url)
            elif domain_id is DomainId.INSTAGRAM:
                info = await self.fetch_info.instagram(remove_query_params(url))
                content = "" if info is None else info.caption or ""
                media_urls = [] if info is None else [media.url for media in info.media]
            else:
                return PostExtractionResult(medias=[], content="", author_md="")
        except Exception:
            logger.exception(f"Failed to extract post info from {url} for domain {domain_id!r}")
            return PostExtractionResult(medias=[], content="", author_md="")

        logger.debug(f"Extracted media URLs: {media_urls}")

        downloader = MediaDownloader(
            self.bot.session,
            media_urls=media_urls,
            headers=headers,
            proxy=proxy,
            ugoira_meta=ugoira_meta,
            fallback_urls=fallback_urls,
        )
        await downloader.start(spoiler=spoiler, filesize_limit=filesize_limit)

        medias: list[Media] = []

        if downloader.ugoira_file is not None:
            medias.append(Media(url=url, file=downloader.ugoira_file))

        for media_url in media_urls:
            file_ = downloader.files.get(media_url)
            medias.append(Media(url=media_url, file=file_))

        logger.debug(f"Downloaded {len(medias)} media files")

        return PostExtractionResult(
            medias=medias, content=content[:2000], author_md="" if info is None else info.author_md
        )

    async def _resolve_author_mention(
        self, resolved_ref: discord.Message, message: discord.Message
    ) -> str:
        assert message.guild is not None

        # Replying to a webhook message
        if resolved_ref.webhook_id is not None:
            author = await self._get_fixed_message_author(resolved_ref, message.guild)

            if author is None:
                return resolved_ref.author.display_name

            # Author of the webhook message is the same as this message's author, don't mention
            if author.id == message.author.id:
                return author.display_name

            return author.mention

        # Replying to a normal message
        if resolved_ref.author.id == message.author.id:
            # Author of the normal message is the same as this message's author, don't mention
            return resolved_ref.author.display_name

        return resolved_ref.author.mention

    async def _send_fixes(
        self,
        message: discord.Message,
        result: FindFixResult,
        *,
        guild_settings: GuildSettings | None,
        filesize_limit: int,
        interaction: Interaction | None = None,
    ) -> SendType | None:
        medias, sauces = result.medias, result.sauces
        medias.extend([Media(url=a.url, file=await a.to_file()) for a in message.attachments])

        show_post_content = (
            None
            if guild_settings is None
            else message.channel.id in guild_settings.show_post_content_channels
        )

        if show_post_content:
            if result.author_md:
                message.content += f"\n-# {result.author_md}"
            if result.content:
                message.content += f"\n{result.content}"

        if len(sauces) > 1:
            sauces_str = "\n".join(f"<{sauce}>" for sauce in sauces)
            message.content += f"\n||{sauces_str}||"
            sauces.clear()

        # If the message was originally replying to another message, since this message
        # will be deleted for a fix, add the reply to the new message containing the fix.
        if (
            message.reference is not None
            and isinstance(resolved_ref := message.reference.resolved, discord.Message)
            and message.guild is not None
        ):
            mention = await self._resolve_author_mention(resolved_ref, message)

            replying_to = translator.translate(
                "replying_to",
                lang=await translator.get_guild_lang(message.guild),
                user=mention,
                url=resolved_ref.jump_url,
            )
            message.content = f"{replying_to}\n{message.content}"

        if medias:
            return await self._send_files(
                message,
                medias,
                sauces,
                guild_settings=guild_settings,
                filesize_limit=filesize_limit,
                interaction=interaction,
            )

        return await self._send_message(
            message, urls=result.urls, guild_settings=guild_settings, interaction=interaction
        )

    @staticmethod
    def _batch_medias(medias: list[Media], filesize_limit: int) -> list[list[Media]]:
        """Batch medias by count (max 10) and total size (max filesize_limit)."""
        batches: list[list[Media]] = []
        current_batch: list[Media] = []
        current_size = 0

        for media in medias:
            file_size = 0 if media.file is None else get_filesize(media.file.fp)

            # If adding this file would exceed limits, start a new batch
            if current_batch and (
                len(current_batch) >= 10 or current_size + file_size > filesize_limit
            ):
                batches.append(current_batch)
                current_batch = []
                current_size = 0

            current_batch.append(media)
            current_size += file_size

        if current_batch:
            batches.append(current_batch)

        return batches

    async def _send_files(  # ruff: ignore[too-many-arguments]
        self,
        message: discord.Message,
        medias: list[Media],
        sauces: list[str],
        *,
        guild_settings: GuildSettings | None,
        filesize_limit: int,
        interaction: Interaction | None = None,
    ) -> SendType | None:
        """Send multiple files in batches of 10 and within filesize limit."""
        guild_lang: str | None = None
        send_type: SendType | None = None

        for chunk in self._batch_medias(medias, filesize_limit):
            kwargs: dict[str, Any] = {}
            if sauces:
                if guild_lang is None:
                    guild_lang = await translator.get_guild_lang(message.guild)

                view = discord.ui.View()
                view.add_item(
                    discord.ui.Button(
                        url=sauces[0], label=translator.translate("sauce", lang=guild_lang)
                    )
                )
                kwargs["view"] = view

            files: list[discord.File] = []
            for media in chunk:
                if media.file is not None:
                    files.append(media.file)
                else:
                    message.content += f"\n{media.url}"

            send_type = await self._send_message(
                message,
                guild_settings=guild_settings,
                medias=chunk,
                interaction=interaction,
                **kwargs,
            )

            message.content = ""

        return send_type

    def _add_original_link_button(
        self,
        urls: list[str] | None,
        show_original_link_btn: bool,
        guild_lang: str,
        kwargs: dict[str, Any],
    ) -> None:
        """Add original link button to kwargs if enabled."""
        if show_original_link_btn and urls:
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(
                    url=urls[0], label=translator.translate("original_link", lang=guild_lang)
                )
            )
            kwargs["view"] = view

    async def _send_via_interaction(
        self,
        interaction: Interaction,
        message: discord.Message,
        files: list[discord.File],
        **kwargs: Any,
    ) -> discord.Message:
        """Send message via interaction."""
        allowed_mentions = discord.AllowedMentions(
            everyone=False, users=False, roles=False, replied_user=False
        )

        if interaction.response.is_done():
            await interaction.followup.send(
                message.content,
                tts=message.tts,
                files=files,
                allowed_mentions=allowed_mentions,
                **kwargs,
            )
        else:
            await interaction.response.send_message(
                message.content,
                tts=message.tts,
                files=files,
                allowed_mentions=allowed_mentions,
                **kwargs,
            )

        return await interaction.original_response()

    async def _get_target_channel(
        self, message: discord.Message, funnel_target_channel: int | None
    ) -> discord.abc.GuildChannel | discord.abc.MessageableChannel | discord.abc.PrivateChannel:
        """Get the target channel for sending the message."""
        if funnel_target_channel is None:
            return message.channel

        return self.bot.get_channel(funnel_target_channel) or await self.bot.fetch_channel(
            funnel_target_channel
        )

    async def _send_via_fix_mode(
        self,
        message: discord.Message,
        webhook_channel: discord.abc.GuildChannel
        | discord.abc.MessageableChannel
        | discord.abc.PrivateChannel,
        files: list[discord.File],
        *,
        fix_mode: FixMode = FixMode.DELETE_AND_RESEND,
        hide_username_suffix: bool = False,
        **kwargs: Any,
    ) -> tuple[discord.Message | None, SendType]:
        """Send message via webhook, reply, or plain resend depending on the fix mode."""
        if fix_mode is FixMode.RESEND:
            return (
                await message.channel.send(message.content, tts=message.tts, files=files, **kwargs),
                "resend",
            )

        if fix_mode is FixMode.DELETE_AND_RESEND:
            webhook = await self._get_or_create_webhook(webhook_channel, message.guild)

            if webhook is not None:
                try:
                    thread = (
                        webhook_channel if isinstance(webhook_channel, discord.Thread) else None
                    )
                    return await self._send_webhook(
                        message,
                        webhook,
                        files=files,
                        thread=thread,
                        hide_username_suffix=hide_username_suffix,
                        **kwargs,
                    ), "webhook"
                except Exception as e:
                    err_message = translator.translate(
                        "failed_to_send_webhook",
                        lang=await translator.get_guild_lang(message.guild),
                    )
                    await message.channel.send(
                        f"{err_message}\n\n{e}", delete_after=ERROR_MSG_DELETE_AFTER
                    )
                    raise

        # fix_mode is REPLY, or no webhook is available
        return await message.reply(
            message.content, tts=message.tts, files=files, mention_author=False, **kwargs
        ), "reply"

    async def _handle_http_exception(
        self,
        e: discord.HTTPException,
        message: discord.Message,
        medias: Sequence[Media],
        guild_settings: GuildSettings | None,
        **kwargs: Any,
    ) -> None:
        """Handle HTTP exceptions during message sending."""
        if e.code == 40005:  # Request entity too large
            message.content += "\n".join(media.url for media in medias)
            await self._send_message(message, guild_settings=guild_settings, **kwargs)
        else:
            raise e

    async def _send_message(
        self,
        message: discord.Message,
        *,
        urls: list[str] | None = None,
        guild_settings: GuildSettings | None,
        medias: Sequence[Media] | None = None,
        interaction: Interaction | None = None,
        **kwargs: Any,
    ) -> SendType | None:
        """Send a message with a webhook, interaction, or reply."""
        fix_message: discord.Message | None = None

        medias = medias or []
        files = [media.file for media in medias if media.file is not None]

        # Extract settings
        disable_delete_reaction = (
            None if guild_settings is None else guild_settings.disable_delete_reaction
        )
        delete_msg_emoji = None if guild_settings is None else guild_settings.delete_msg_emoji
        funnel_target_channel = (
            None if guild_settings is None else guild_settings.funnel_target_channel
        )
        show_original_link_btn = (
            False if guild_settings is None else guild_settings.show_original_link_btn
        )
        remove_delete_reaction_after = (
            None if guild_settings is None else guild_settings.remove_delete_reaction_after
        )
        remove_rotate_reaction_after = (
            None if guild_settings is None else guild_settings.remove_rotate_reaction_after
        )
        rotate_fix_reaction = (
            False if guild_settings is None else guild_settings.rotate_fix_reaction
        )

        # Determine the fix mode, the user's setting overrides the guild's
        user_settings = await UserSettings.get_or_none(id=message.author.id)
        fix_mode = FixMode.DELETE_AND_RESEND if guild_settings is None else guild_settings.fix_mode
        if user_settings is not None and user_settings.fix_mode is not None:
            fix_mode = user_settings.fix_mode

        # Add original link button if needed
        if show_original_link_btn and urls:
            guild_lang = await translator.get_guild_lang(message.guild)
            self._add_original_link_button(urls, show_original_link_btn, guild_lang, kwargs)

        # Send message via interaction or webhook/channel
        if interaction is not None:
            fix_message = await self._send_via_interaction(interaction, message, files, **kwargs)
            send_type = "interaction"
        else:
            try:
                webhook_channel = await self._get_target_channel(message, funnel_target_channel)
                fix_message, send_type = await self._send_via_fix_mode(
                    message,
                    webhook_channel,
                    files,
                    fix_mode=fix_mode,
                    hide_username_suffix=guild_settings is not None
                    and guild_settings.hide_webhook_suffix
                    and await sponsors.is_guild_unlocked(guild_settings.id),
                    **kwargs,
                )
            except discord.HTTPException as e:
                await self._handle_http_exception(e, message, medias, guild_settings, **kwargs)
                return None

        if fix_message is not None and message.guild is not None:
            await FixedMessage.create(
                id=fix_message.id,
                guild_id=message.guild.id,
                channel_id=fix_message.channel.id,
                author_id=message.author.id,
                send_type=send_type,
            )

        await self._add_delete_reaction(
            message,
            interaction,
            fix_message,
            disable_delete_reaction=disable_delete_reaction,
            delete_msg_emoji=delete_msg_emoji,
            remove_delete_reaction_after=remove_delete_reaction_after,
            remove_rotate_reaction_after=remove_rotate_reaction_after,
            rotate_fix_reaction=rotate_fix_reaction,
        )
        return send_type

    async def _add_delete_reaction(  # ruff: ignore[too-many-arguments]
        self,
        message: discord.Message,
        interaction: Interaction | None,
        fix_message: discord.Message | None,
        *,
        disable_delete_reaction: bool | None,
        delete_msg_emoji: str | None,
        remove_delete_reaction_after: int | None = None,
        remove_rotate_reaction_after: int | None = None,
        rotate_fix_reaction: bool = False,
    ) -> None:
        if interaction is None and fix_message is not None and rotate_fix_reaction:
            with contextlib.suppress(discord.Forbidden, discord.HTTPException):
                await fix_message.add_reaction(ROTATE_FIX_EMOJI)
                if remove_rotate_reaction_after is not None:
                    asyncio.create_task(
                        self._schedule_remove_reaction(
                            fix_message, ROTATE_FIX_EMOJI, remove_rotate_reaction_after
                        )
                    )

        if (
            not disable_delete_reaction
            and delete_msg_emoji
            and interaction is None
            and fix_message is not None
        ):
            guild_id = message.guild.id if message.guild else "DM"
            err_message = f"Failed to add reaction {delete_msg_emoji!r} to message {fix_message.id} in {guild_id}"

            try:
                await fix_message.add_reaction(delete_msg_emoji)
            except discord.Forbidden:
                logger.warning(err_message)
                with contextlib.suppress(discord.Forbidden):
                    await fix_message.reply(
                        translator.translate(
                            "no_perms_to_add_reactions",
                            lang=await translator.get_guild_lang(message.guild),
                        ),
                        delete_after=ERROR_MSG_DELETE_AFTER,
                    )
            except discord.HTTPException as e:
                if e.code != 50035:  # Invalid Form Body (emoji), user error so ignore
                    capture_exception(e)
                with contextlib.suppress(discord.Forbidden):
                    await fix_message.reply(
                        translator.translate(
                            "add_reaction_error",
                            lang=await translator.get_guild_lang(message.guild),
                            emoji=delete_msg_emoji,
                        ),
                        delete_after=ERROR_MSG_DELETE_AFTER,
                    )
            else:
                if remove_delete_reaction_after is not None:
                    asyncio.create_task(
                        self._schedule_remove_reaction(
                            fix_message, delete_msg_emoji, remove_delete_reaction_after
                        )
                    )

    @staticmethod
    async def _schedule_remove_reaction(message: discord.Message, emoji: str, seconds: int) -> None:
        await asyncio.sleep(seconds)
        with contextlib.suppress(discord.HTTPException):
            if message.guild is not None:
                await message.remove_reaction(emoji, message.guild.me)

    async def _send_webhook(
        self,
        message: discord.Message,
        webhook: discord.Webhook,
        files: list[discord.File] | None = None,
        thread: discord.Thread | None = None,
        *,
        hide_username_suffix: bool = False,
        **kwargs: Any,
    ) -> discord.Message:
        files = files or []
        suffix = "" if hide_username_suffix else USERNAME_SUFFIX
        return await webhook.send(
            message.content,
            username=f"{sanitize_username(message.author.display_name)}{suffix}",
            avatar_url=message.author.display_avatar.url,
            tts=message.tts,
            wait=True,
            files=files,
            silent=True,
            thread=thread or discord.utils.MISSING,
            **kwargs,
        )

    async def _get_or_create_webhook(
        self,
        channel: discord.abc.GuildChannel
        | discord.abc.MessageableChannel
        | discord.abc.PrivateChannel,
        guild: discord.Guild | None,
    ) -> discord.Webhook | None:
        # Threads can't own webhooks, but their parent's webhook can post into them
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if not isinstance(parent, discord.TextChannel | discord.ForumChannel):
            return None

        try:
            webhooks = await parent.webhooks()
        except discord.Forbidden:
            if isinstance(channel, discord.Thread | discord.TextChannel):
                with contextlib.suppress(discord.Forbidden):
                    await channel.send(
                        translator.translate(
                            "no_perms_to_manage_webhooks",
                            lang=await translator.get_guild_lang(guild),
                        ),
                        delete_after=ERROR_MSG_DELETE_AFTER,
                    )
            return None

        webhook_name = self.bot.user.name
        webhook = discord.utils.get(webhooks, name=webhook_name)
        if webhook is None:
            webhook = await parent.create_webhook(
                name=webhook_name, avatar=await self.bot.user.display_avatar.read()
            )

        self._own_webhook_ids.add(webhook.id)
        return webhook

    async def _handle_reply(self, message: discord.Message, resolved_ref: discord.Message) -> None:
        if message.content.startswith("$"):
            return

        guild = message.guild
        if guild is None:
            return

        author = await self._get_fixed_message_author(resolved_ref, guild)
        # Can't find author or author is a bot or the author is the same as the message author
        if author is None or author.bot or author.id == message.author.id:
            return

        try:
            await message.reply(
                translator.translate(
                    "replying_to",
                    lang=await translator.get_guild_lang(guild),
                    user=author.mention,
                    url=resolved_ref.jump_url,
                ),
                mention_author=False,
                silent=True,
            )
        except discord.Forbidden:
            logger.warning(f"No permission to send reply in {message.channel.id=} in {guild.id=}")
        except discord.HTTPException as e:
            if e.code == 50035:  # Invalid Form Body, mostly due to "Unknown message", so ignore
                return
            capture_exception(e)

    @commands.Cog.listener("on_raw_reaction_add")
    async def notify_user_on_react(self, payload: discord.RawReactionActionEvent) -> None:  # ruff: ignore[too-many-return-statements]
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return

        fixed = await FixedMessage.get_or_none(id=payload.message_id)
        if fixed is not None:
            author_id = fixed.author_id
        else:
            # Legacy detection for messages sent before fixed messages were tracked.
            # Fixed messages are either webhook messages (Discord doesn't include
            # message_author_id for those) or replies sent by the bot itself.
            if (
                payload.message_author_id is not None
                and payload.message_author_id != self.bot.user.id
            ):
                return

            channel_id = payload.channel_id
            channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
            if isinstance(
                channel, discord.ForumChannel | discord.CategoryChannel | discord.abc.PrivateChannel
            ):
                return

            try:
                message = await channel.fetch_message(payload.message_id)
            except discord.NotFound:
                return
            except discord.Forbidden:
                logger.warning(
                    f"Failed to fetch message in {channel!r}, bot perms: {channel.permissions_for(channel.guild.me)}"
                )
                return

            fixed_message = await self._resolve_fixed_message(message)
            if fixed_message is None:
                return

            _, author_id = fixed_message

        if author_id == payload.user_id:
            return

        settings, _ = await UserSettings.get_or_create(id=author_id)
        if not settings.notify_on_react:
            return

        try:
            user = self.bot.get_user(author_id) or await self.bot.fetch_user(author_id)
        except Exception as e:
            logger.error(f"Failed to fetch user with ID {author_id}: {e}")
            return

        try:
            dm_message = translator.translate(
                "notify_on_react_msg",
                lang=settings.lang or DEFAULT_LANG,
                emoji=payload.emoji,
                user=f"<@{payload.user_id}>",
                message_link=f"https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id}",
            )
            await user.send(dm_message)
        except Exception as e:
            logger.error(f"Failed to send notification DM to user {payload.user_id}: {e}")

    @commands.Cog.listener("on_raw_reaction_add")
    async def manage_reaction_removal(self, payload: discord.RawReactionActionEvent) -> None:  # ruff: ignore[too-many-return-statements]
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return

        settings, _ = await GuildSettings.get_or_create(id=payload.guild_id)
        if str(payload.emoji) != settings.delete_msg_emoji:
            return

        channel_id = payload.channel_id
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if isinstance(
            channel, discord.ForumChannel | discord.CategoryChannel | discord.abc.PrivateChannel
        ):
            return

        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.NotFound:
            return
        except discord.Forbidden:
            logger.warning(
                f"Failed to fetch message in {channel!r}, bot perms: {channel.permissions_for(channel.guild.me)}"
            )
            return

        if (guild := message.guild) is None:
            return

        fixed_message = await self._resolve_fixed_message(message)
        if fixed_message is None:
            return

        _, author_id = fixed_message

        if payload.user_id == author_id:
            try:
                await message.delete()
            except discord.Forbidden:
                logger.warning(f"Failed to delete message in {channel.id=} in {guild.id=}")
                with contextlib.suppress(discord.Forbidden):
                    await message.reply(
                        translator.translate(
                            "no_perms_to_delete_msg", lang=await translator.get_guild_lang(guild)
                        ),
                        delete_after=ERROR_MSG_DELETE_AFTER,
                    )

    @commands.Cog.listener("on_raw_reaction_add")
    async def manage_rotate_fix_reaction(self, payload: discord.RawReactionActionEvent) -> None:  # ruff: ignore[complex-structure, too-many-return-statements, too-many-branches, too-many-locals, too-many-statements]
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return

        if str(payload.emoji) != ROTATE_FIX_EMOJI:
            return

        settings, _ = await GuildSettings.get_or_create(id=payload.guild_id)
        if not settings.rotate_fix_reaction:
            return

        channel_id = payload.channel_id
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if isinstance(
            channel, discord.ForumChannel | discord.CategoryChannel | discord.abc.PrivateChannel
        ):
            return

        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.NotFound:
            return
        except discord.Forbidden:
            logger.warning(
                f"Failed to fetch message in {channel!r}, bot perms: {channel.permissions_for(channel.guild.me)}"
            )
            return

        if (guild := message.guild) is None:
            return

        fixed_message = await self._resolve_fixed_message(message)
        if fixed_message is None:
            return

        send_type, author_id = fixed_message

        if payload.user_id != author_id:
            return

        # Find the first domain that has a next fix method to rotate to
        urls = extract_urls(message.content)
        first_domain: Domain | None = None
        next_fix: FixMethod | None = None

        for url, _ in urls:
            parsed_result = _reverse_parse_fixed_url(url)
            if parsed_result is None:
                continue
            domain, current_fix_method, _ = parsed_result
            if first_domain is None:
                first_domain = domain
                next_fix = _get_next_fix_method(domain, current_fix_method.id)
                if next_fix is None:
                    return  # Domain has only one fix method
                break

        if first_domain is None or next_fix is None:
            return

        # Replace every URL that belongs to the same domain with the new fix applied
        new_content = message.content
        for url, _ in urls:
            parsed_result = _reverse_parse_fixed_url(url)
            if parsed_result is None:
                continue
            domain, _, original_url = parsed_result
            if domain.id != first_domain.id:
                continue

            if settings.translate_target_lang:
                # The reversed URL still carries the previous fix's /{lang} suffix
                original_url = self._remove_translation(
                    original_url, translang=settings.translate_target_lang
                )

            new_url = _apply_fix_to_url(original_url, next_fix, domain.id)
            if new_url is None:
                continue

            if next_fix.id in TRANSLATABLE_FIX_METHOD_IDS and settings.translate_target_lang:
                new_url = self._apply_translation(new_url, translang=settings.translate_target_lang)

            new_content = new_content.replace(url, new_url)

        if new_content == message.content:
            return

        try:
            if send_type == "webhook":
                webhook = await self._get_or_create_webhook(message.channel, guild)
                if webhook is None:
                    return
                thread = (
                    message.channel
                    if isinstance(message.channel, discord.Thread)
                    else discord.utils.MISSING
                )
                await webhook.edit_message(message.id, content=new_content, thread=thread)
            else:
                await message.edit(
                    content=new_content,
                    allowed_mentions=discord.AllowedMentions(replied_user=False),
                )
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.warning(f"Failed to edit message for fix rotation in {guild.id=}: {e}")
            return

        if payload.member is not None:
            await remove_reaction_safe(message, ROTATE_FIX_EMOJI, payload.member)

    @commands.Cog.listener("on_raw_message_delete")
    async def remove_fixed_message_record(self, payload: discord.RawMessageDeleteEvent) -> None:
        await FixedMessage.filter(id=payload.message_id).delete()

    @commands.Cog.listener("on_raw_bulk_message_delete")
    async def remove_fixed_message_records(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        await FixedMessage.filter(id__in=payload.message_ids).delete()

    @staticmethod
    async def _is_proxy_trigger(message: discord.Message) -> bool:
        """Whether this message matches one of its author's proxy tags.

        Such messages are left to the proxy bot (e.g. Tupperbox), whose own message is fixed
        instead if bot visibility is on.
        """
        if message.author.bot:
            return False
        user_settings = await UserSettings.get_or_none(id=message.author.id)
        return user_settings is not None and any(
            tag.matches(message.content) for tag in user_settings.proxy_tags
        )

    @commands.Cog.listener("on_message")
    async def embed_fixer(self, message: discord.Message) -> None:
        if message.content.startswith(f"{self.bot.user.mention} jsk py"):
            return

        channel, guild, author = message.channel, message.guild, message.author

        if (
            message.webhook_id in self._own_webhook_ids
            or self._is_fixed_webhook_message(message)
            or self.bot.user.id == author.id
            or guild is None
            or await IgnoreMe.contains(author.id)
        ):
            return

        guild_settings, _ = await GuildSettings.get_or_create(id=guild.id)
        whitelist_role_skip = (
            isinstance(author, discord.Member)
            and guild_settings.whitelist_role_ids
            and not any(role.id in guild_settings.whitelist_role_ids for role in author.roles)
        )
        if (
            self._skip_channel(guild_settings, channel.id)
            or (not guild_settings.bot_visibility and author.bot)
            or whitelist_role_skip
            or await self._is_proxy_trigger(message)
        ):
            return

        try:
            result = await self._find_fixes(
                message, settings=guild_settings, filesize_limit=guild.filesize_limit
            )
        except Exception as e:
            capture_exception(e)
            return

        logger.debug(f"FindFixResult for message {message.id} in {guild.id=}: {result}")

        if result.fix_found:
            try:
                send_type = await self._send_fixes(
                    message,
                    result,
                    guild_settings=guild_settings,
                    filesize_limit=guild.filesize_limit,
                )
            except discord.HTTPException:
                logger.warning(f"Failed to send fixes in {channel.id=} in {guild.id=}")
                return
            except Exception as e:
                capture_exception(e)
                return

            if send_type == "webhook":
                await self.delete_message_safe(message, channel, guild)
            elif send_type in {"reply", "resend"}:
                if not guild_settings.disable_embed_suppression:
                    await self.suppress_embed_safe(message, channel, guild)
                await remove_reaction_safe(message, "⌛", guild.me)

        # If this is a normal message (no embed fix found) replying to a webhook message,
        # reply to this message containing mention to the original author of the webhook message.
        elif (
            message.reference is not None
            and isinstance(resolved_ref := message.reference.resolved, discord.Message)
            and resolved_ref.webhook_id is not None
            and not author.bot
            and not guild_settings.disable_webhook_reply
        ):
            await self._handle_reply(message, resolved_ref)

    async def suppress_embed_safe(
        self,
        message: discord.Message,
        channel: discord.abc.MessageableChannel,
        guild: discord.Guild,
    ) -> None:
        try:
            await message.edit(suppress=True)
        except discord.Forbidden:
            logger.warning(f"Failed to suppress embed in {channel.id=} in {guild.id=}")
        except discord.NotFound:
            pass

    async def delete_message_safe(
        self,
        message: discord.Message,
        channel: discord.abc.MessageableChannel,
        guild: discord.Guild,
    ) -> None:
        try:
            await message.delete()
        except discord.Forbidden:
            logger.warning(f"Failed to delete message in {channel.id=} in {guild.id=}")
            with contextlib.suppress(discord.HTTPException):
                await message.reply(
                    translator.translate(
                        "no_perms_to_delete_msg", lang=await translator.get_guild_lang(guild)
                    ),
                    delete_after=ERROR_MSG_DELETE_AFTER,
                )
        except discord.NotFound:
            pass

    async def base_ctx_menu(
        self, i: Interaction, message: discord.Message, *, extract_media: bool
    ) -> None:
        await i.response.defer()

        if i.guild_id is not None:
            guild_settings = await GuildSettings.get_or_none(id=i.guild_id)
        else:
            guild_settings = None

        if i.channel_id is not None and self._skip_channel(guild_settings, i.channel_id):
            return

        result = await self._find_fixes(
            message,
            settings=guild_settings,
            filesize_limit=DEFAULT_FILESIZE_LIMIT if i.guild is None else i.guild.filesize_limit,
            extract_media=extract_media,
            is_ctx_menu=True,
        )

        if result.fix_found:
            try:
                await self._send_fixes(
                    message,
                    result,
                    guild_settings=guild_settings,
                    filesize_limit=DEFAULT_FILESIZE_LIMIT
                    if i.guild is None
                    else i.guild.filesize_limit,
                    interaction=i,
                )
            except discord.Forbidden:
                logger.warning(f"Failed to send fixes in {i.channel_id=} in {i.guild_id=}")
        else:
            guild_lang = await translator.get_guild_lang(i.guild)
            key = "nsfw_link_skipped" if result.nsfw_skipped else "no_fixes_found"
            # The deferred response is public, so the first followup would inherit that;
            # delete it so the followup is sent as a new ephemeral message.
            await i.delete_original_response()
            await i.followup.send(translator.translate(key, lang=guild_lang), ephemeral=True)

    async def fix_embed(self, i: Interaction, message: discord.Message) -> None:
        await self.base_ctx_menu(i, message, extract_media=False)

    async def extract_medias(self, i: Interaction, message: discord.Message) -> None:
        await self.base_ctx_menu(i, message, extract_media=True)

    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.command(name="fix", description=locale_str("fix_url_command_desc"))
    @app_commands.rename(
        link=locale_str("fix_url_param"), extract_media=locale_str("fix_url_extract_media_param")
    )
    @app_commands.describe(
        link=locale_str("fix_url_param_desc"),
        extract_media=locale_str("fix_url_extract_media_param_desc"),
    )
    async def fix_url_command(self, i: Interaction, link: str, extract_media: bool = False) -> None:
        assert i.channel is not None
        await i.response.defer()

        mock_message = MockMessage(content=link, channel=i.channel, guild=i.guild, author=i.user)

        result = await self._find_fixes(
            mock_message,
            settings=None,
            filesize_limit=DEFAULT_FILESIZE_LIMIT if i.guild is None else i.guild.filesize_limit,
            extract_media=extract_media,
        )

        if result.fix_found:
            guild_lang = await translator.get_guild_lang(i.guild)
            response_content = mock_message.content

            if extract_media and result.medias:
                files: list[discord.File] = []
                for media in result.medias[:10]:
                    if media.file is not None:
                        files.append(media.file)
                    else:
                        response_content += f"\n{media.url}"

                kwargs: dict[str, Any] = {}
                if result.sauces:
                    view = discord.ui.View()
                    view.add_item(
                        discord.ui.Button(
                            url=result.sauces[0],
                            label=translator.translate("sauce", lang=guild_lang),
                        )
                    )
                    kwargs["view"] = view

                await i.followup.send(response_content, files=files, **kwargs)
            else:
                await i.followup.send(response_content)
        else:
            guild_lang = await translator.get_guild_lang(i.guild)
            key = "nsfw_link_skipped" if result.nsfw_skipped else "no_fixes_found"
            # The deferred response is public, so the first followup would inherit that;
            # delete it so the followup is sent as a new ephemeral message.
            await i.delete_original_response()
            await i.followup.send(translator.translate(key, lang=guild_lang), ephemeral=True)


async def setup(bot: EmbedFixer) -> None:
    await bot.add_cog(FixerCog(bot))
