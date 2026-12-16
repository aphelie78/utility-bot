import asyncio
import gc
import logging
import logging.handlers
import os
import sys
import time

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from core.cache import CacheManager
from core.database import Database
from core.maintenance import prune_old_rows
from core.memory import rss_mb
from core.rate_limiter import CommandRateLimiter
from core.v2_components import enable_v2_embeds

enable_v2_embeds()

load_dotenv()


def setup_logging() -> None:
    """Configure structured logging to stdout + a rotating file."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    fmt = logging.Formatter(
        "[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    # Rotating file handler (5 MB × 3 backups)
    file_handler = logging.handlers.RotatingFileHandler(
        "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # Quiet down noisy discord.py internals
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)


log = logging.getLogger("discord.bot")


class Bot(commands.Bot):
    def __init__(self) -> None:
        # Privileged intents still required in the Developer Portal:
        # Server Members (lookups only — members are not cached) and Message Content.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.guild_reactions = True
        intents.message_content = True
        intents.voice_states = True
        intents.members = True
        # Voice members stay cached only while they are in a channel.
        # Everyone else is fetched on demand, so a large server does not sit in RAM.
        cache_flags = discord.MemberCacheFlags.none()
        cache_flags.voice = True
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=False, replied_user=False)
        super().__init__(
            command_prefix=commands.when_mentioned_or("-"),
            intents=intents,
            help_command=None,
            allowed_mentions=mentions,
            chunk_guilds_at_startup=False,
            member_cache_flags=cache_flags,
            max_messages=80,
        )
        self.db = Database("bot.db")
        self.cache = CacheManager()
        self.rate_limiter = CommandRateLimiter(interval=0.8)
        self.start_time = time.time()
        self._guard_task: asyncio.Task | None = None
        self.before_invoke(self._prefix_throttle)

    async def _prefix_throttle(self, ctx: commands.Context) -> None:
        await self.rate_limiter.wait()

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.cache.connect()
        self._guard_task = asyncio.create_task(self._memory_guard(), name="memory-guard")

        # Dynamically load all feature modules (folder-based modular architecture)
        modules_dir = os.path.join(os.path.dirname(__file__), "modules")
        for item in sorted(os.listdir(modules_dir)):
            item_path = os.path.join(modules_dir, item)
            if os.path.isdir(item_path) and not item.startswith("__"):
                ext = f"modules.{item}"
                try:
                    await self.load_extension(ext)
                    log.info("Loaded module: %s", ext)
                except Exception:
                    log.exception("Failed to load module %s", ext)

        self.tree.on_error = self.on_app_command_error

        dev_guild = os.getenv("DEV_GUILD_ID")
        if dev_guild:
            # Guild sync is instant, handy while developing.
            guild = discord.Object(id=int(dev_guild))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Synced commands to dev guild %s", dev_guild)
        else:
            await self.tree.sync()
            log.info("Synced commands globally")

    async def _memory_guard(self) -> None:
        """Keep RSS under the 256 MB host limit and prune stale stat rows."""
        await self.wait_until_ready()
        ticks = 0
        while not self.is_closed():
            try:
                await asyncio.sleep(120)
                ticks += 1
                used = rss_mb()
                if used >= 180:
                    log.warning("RSS is %.1f MB. Clearing the read cache and collecting garbage.", used)
                    await self.cache.clear()
                    gc.collect()
                    log.info("RSS after trim: %.1f MB", rss_mb())
                elif ticks % 15 == 0:
                    log.info("RSS %.1f MB / 256 MB budget", used)
                # About every 6 hours.
                if ticks % 180 == 0:
                    await prune_old_rows(self.db)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Memory guard tick failed")

    async def on_ready(self) -> None:
        log.info(
            "Logged in as %s (%s). Low-memory mode: voice-only member cache, 80 messages, 1 MB SQLite cache.",
            self.user,
            self.user.id if self.user else "?",
        )

        from core.theme import STATUS

        status_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }
        bot_status = status_map.get(STATUS.mode.lower(), discord.Status.idle)
        text = STATUS.text.format(guilds=len(self.guilds))
        act_type = STATUS.type.lower()
        if act_type == "custom":
            activity = discord.CustomActivity(name=text)
        else:
            type_map = {
                "watching": discord.ActivityType.watching,
                "playing": discord.ActivityType.playing,
                "listening": discord.ActivityType.listening,
                "competing": discord.ActivityType.competing,
            }
            activity = discord.Activity(
                type=type_map.get(act_type, discord.ActivityType.watching),
                name=text,
            )

        await self.change_presence(status=bot_status, activity=activity)

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            message = "❌ You don't have permission to use that command."
        elif isinstance(error, app_commands.CheckFailure):
            if interaction.response.is_done():
                return
            message = "❌ Only the **Server Owner** or members with **Administrator** permissions can use this command."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"⏳ You're on cooldown. Try again in **{error.retry_after:.1f}s**."
        elif isinstance(error, app_commands.CommandSignatureMismatch):
            message = "🔄 Command tree updated! Please run the command again."
            if interaction.guild:
                try:
                    self.tree.copy_global_to(guild=interaction.guild)
                    await self.tree.sync(guild=interaction.guild)
                except Exception:
                    pass
        else:
            log.exception("Unhandled command error", exc_info=error)
            message = "⚠️ Something went wrong. Please try again."

        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        elif isinstance(error, commands.MissingPermissions):
            await ctx.send("❌ You don't have permission to use that command.")
        elif isinstance(error, commands.CheckFailure):
            return
        elif isinstance(error, commands.BadArgument):
            await ctx.send(f"❌ Invalid argument: {error}")
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(f"❌ Missing required parameter: `{error.param.name}`")
        else:
            log.exception("Prefix command error: %s", error)
            await ctx.send("⚠️ Something went wrong processing that command.")

    async def close(self) -> None:
        if self._guard_task is not None:
            self._guard_task.cancel()
            try:
                await self._guard_task
            except asyncio.CancelledError:
                pass
        await super().close()  # unloads cogs first so they can flush their data
        await self.cache.close()
        await self.db.close()
        log.info("Bot shut down cleanly.")


def main() -> None:
    setup_logging()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in your .env file.")
    Bot().run(token, log_handler=None)


if __name__ == "__main__":
    main()
