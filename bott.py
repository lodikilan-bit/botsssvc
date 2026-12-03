import asyncio
import logging
import os
import sys

import discord
from discord.ext import commands

# ==========================================
# CONFIGURATION
# ==========================================
OWNER_ID = int(os.getenv("OWNER_ID", "1480966847435378878"))
COMMAND_PREFIX = "."
MAX_SELFBOTS = 10

WATCHDOG_INTERVAL = 20
REJOIN_DELAY = 2.5
DISCONNECT_SETTLE = 1.5
CONNECT_TIMEOUT = 60
START_STAGGER = 1.5     # seconds between each account login
RETRY_DELAY = 8.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
log = logging.getLogger("vc-selfbot")
logging.getLogger("discord").setLevel(logging.WARNING)

all_clients: list["SelfBot"] = []
TARGETS: dict[int, int] = {}

def get_selfbot_tokens() -> list[str]:
    tokens = []
    for i in range(1, MAX_SELFBOTS + 1):
        token = os.getenv(f"SELFBOT_TOKEN_{i}", "").strip().strip('"').strip("'")
        if token:
            tokens.append(token)
    return tokens


def make_intents():
    try:
        intents = discord.Intents.default()
    except AttributeError:
        return None
    intents.members = True
    intents.message_content = True
    return intents


# ==========================================
class SelfBot(commands.Bot):
    def __init__(self, index: int, is_controller: bool = False):
        super().__init__(
            command_prefix=COMMAND_PREFIX,
            self_bot=True,
            help_command=None,
            intents=make_intents(),
        )
        self.index = index
        self.is_controller = is_controller
        self.voice_locks: dict[int, asyncio.Lock] = {}
        self.connect_gen: dict[int, int] = {}

    async def on_ready(self):
        log.info("Logged in: %s (slot %d)", self.user, self.index)

    async def on_message(self, message):
        if self.user and message.author.id == self.user.id:
            await self.process_commands(message)


# ==========================================
# VOICE CORE
# ==========================================
def bump_gen(client: SelfBot, guild_id: int) -> int:
    gen = client.connect_gen.get(guild_id, 0) + 1
    client.connect_gen[guild_id] = gen
    return gen


async def connect_client(client: SelfBot, guild_id: int, channel_id: int, gen: int | None = None) -> bool:
    if not client.is_ready():
        try:
            await asyncio.wait_for(client.wait_until_ready(), timeout=45)
        except asyncio.TimeoutError:
            log.warning("[%d] not ready, skip", client.index)
            return False

    channel = client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(channel_id)
        except Exception as e:
            log.warning("[%d] cannot resolve channel %s: %r", client.index, channel_id, e)
            return False

    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        log.warning("[%d] %s is not a voice channel", client.index, channel_id)
        return False

    lock = client.voice_locks.setdefault(guild_id, asyncio.Lock())
    async with lock:
        if gen is not None and client.connect_gen.get(guild_id) != gen:
            return False

        guild = channel.guild

        for vc in list(client.voice_clients):
            if vc.guild and vc.guild.id == guild_id and not vc.is_connected():
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass

        voice = discord.utils.get(client.voice_clients, guild=guild)

        try:
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id == channel.id:
                    return True
                await voice.move_to(channel)
                log.info("[%d] moved to %s", client.index, channel)
                return True

            if isinstance(channel, discord.StageChannel):
                await channel.connect(
                    self_mute=True,
                    self_deaf=True,
                    timeout=CONNECT_TIMEOUT,
                    reconnect=True,
                )
                await guild.change_voice_state(
                    channel=channel, self_mute=True, self_deaf=True, suppress=True
                )
                log.info("[%d] joined stage %s", client.index, channel)
                return True

            await channel.connect(
                self_mute=True,
                self_deaf=True,
                timeout=CONNECT_TIMEOUT,
                reconnect=True,
            )
            log.info("[%d] joined %s", client.index, channel)
            return True

        except discord.ClientException as e:
            if "already connected" in str(e).lower():
                vc = discord.utils.get(client.voice_clients, guild=guild)
                if vc:
                    await vc.move_to(channel)
                    return True
            log.warning("[%d] ClientException: %r", client.index, e)
            return False
        except Exception as e:
            log.warning("[%d] join failed: %r", client.index, e)
            return False


async def disconnect_client(client: SelfBot, guild_id: int) -> bool:
    guild = client.get_guild(guild_id)
    if guild is None:
        return False
    voice = discord.utils.get(client.voice_clients, guild=guild)
    if voice is None:
        return True
    try:
        await voice.disconnect(force=False)
        log.info("[%d] left voice", client.index)
    except Exception as e:
        log.warning("[%d] graceful leave failed (%r), forcing", client.index, e)
        try:
            await voice.disconnect(force=True)
        except Exception:
            pass
    await asyncio.sleep(DISCONNECT_SETTLE)
    return True


# ==========================================
# WATCHDOG + VOICE HANDLER
# ==========================================
def make_watchdog(client: SelfBot):
    async def watchdog():
        try:
            await client.wait_until_ready()
        except Exception:
            return
        while not client.is_closed():
            await asyncio.sleep(WATCHDOG_INTERVAL)
            if not client.is_ready():
                continue
            for guild_id, channel_id in list(TARGETS.items()):
                if TARGETS.get(guild_id) != channel_id:
                    continue
                gen = client.connect_gen.get(guild_id, 0)
                guild = client.get_guild(guild_id)
                if guild is None:
                    continue
                voice = discord.utils.get(client.voice_clients, guild=guild)
                if voice and voice.is_connected() and voice.channel and voice.channel.id == channel_id:
                    continue
                await connect_client(client, guild_id, channel_id, gen)
    return watchdog


def make_voice_handler(client: SelfBot):
    async def on_voice_state_update(member, before, after):
        if client.user is None or member.id != client.user.id:
            return
        guild_id = member.guild.id
        channel_id = TARGETS.get(guild_id)
        if channel_id is None:
            return
        if before.channel is None or after.channel is not None:
            return
        gen = client.connect_gen.get(guild_id, 0)
        await asyncio.sleep(REJOIN_DELAY)
        if TARGETS.get(guild_id) != channel_id or client.connect_gen.get(guild_id, 0) != gen:
            return
        await connect_client(client, guild_id, channel_id, gen)
    return on_voice_state_update


# ==========================================
# COMMANDS (controller only)
# ==========================================
def register_commands(client: SelfBot):
    @client.command(name="join")
    async def join_cmd(ctx, channel_id: int):
        if ctx.author.id != OWNER_ID or ctx.guild is None:
            return

        channel = client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await client.fetch_channel(channel_id)
            except Exception:
                await ctx.send("channel not found")
                return
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            await ctx.send("not a voice channel")
            return

        guild_id = ctx.guild.id
        TARGETS[guild_id] = channel.id
        gens = [bump_gen(c, guild_id) for c in all_clients]

        results = await asyncio.gather(
            *(connect_client(c, guild_id, channel.id, g) for c, g in zip(all_clients, gens)),
            return_exceptions=True,
        )
        ok = sum(1 for r in results if r is True)
        await ctx.send(f"joined {ok}/{len(all_clients)}")
        log.info("join %s -> %d/%d", channel.id, ok, len(all_clients))

    @client.command(name="disconnect")
    async def disconnect_cmd(ctx):
        if ctx.author.id != OWNER_ID or ctx.guild is None:
            return
        guild_id = ctx.guild.id
        TARGETS.pop(guild_id, None)
        for c in all_clients:
            bump_gen(c, guild_id)
        await asyncio.gather(
            *(disconnect_client(c, guild_id) for c in all_clients),
            return_exceptions=True,
        )
        await ctx.send("disconnected")
        log.info("disconnect %d", guild_id)

    @client.command(name="vcstatus")
    async def vcstatus_cmd(ctx):
        if ctx.author.id != OWNER_ID or ctx.guild is None:
            return
        lines = []
        for c in all_clients:
            vc = discord.utils.get(c.voice_clients, guild=ctx.guild)
            state = vc.channel.name if vc and vc.is_connected() and vc.channel else "out"
            lines.append(f"{c.index}: {state}")
        await ctx.send("```\n" + "\n".join(lines) + "\n```")


# ==========================================
# SUPERVISOR
# ==========================================
async def run_client(client: SelfBot, token: str):
    await asyncio.sleep(client.index * START_STAGGER)
    while True:
        try:
            await client.start(token, reconnect=True)
            log.warning("[%d] client stopped", client.index)
        except discord.LoginFailure:
            log.error("[%d] LOGIN FAILED - invalid or expired token", client.index)
            return
        except Exception as e:
            log.warning("[%d] crashed: %r", client.index, e)
        try:
            if not client.is_closed():
                await client.close()
        except Exception:
            pass
        await asyncio.sleep(RETRY_DELAY)


async def main():
    global all_clients

    log.info("discord.py %s | python %s", getattr(discord, "__version__", "?"), sys.version.split()[0])
    if not hasattr(discord, "Intents"):
        log.error("wrong discord package - need discord.py>=2.4")
        return

    try:
        import nacl  # noqa: F401
    except ImportError:
        log.error("PyNaCl missing - voice will not work (pip install PyNaCl)")
        return

    if OWNER_ID == 0:
        log.error("OWNER_ID not set")
        return

    tokens = get_selfbot_tokens()
    if not tokens:
        log.error("no SELFBOT_TOKEN_n found")
        return
    for i, t in enumerate(tokens, 1):
        log.info("token %d: len=%d prefix=%s", i, len(t), t[:6])

    all_clients = [SelfBot(i, is_controller=(i == 0)) for i in range(len(tokens))]
    register_commands(all_clients[0])

    for c in all_clients:
        c.on_voice_state_update = make_voice_handler(c)
        asyncio.create_task(make_watchdog(c)())

    await asyncio.gather(*(run_client(c, t) for c, t in zip(all_clients, tokens)))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("fatal")