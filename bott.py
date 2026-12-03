import asyncio
import logging
import os
import discord

# ==========================================
# CONFIGURATION
# ==========================================
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
COMMAND_PREFIX = "."
MAX_SELFBOTS = 10
# ==========================================

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s: %(message)s",
)
log = logging.getLogger("vc-selfbot")
discord_logger = logging.getLogger("discord")
discord_logger.setLevel(logging.WARNING)

def get_selfbot_tokens():
    tokens = []
    for i in range(1, MAX_SELFBOTS + 1):
        token = os.getenv(f"SELFBOT_TOKEN_{i}", "").strip()
        if token:
            tokens.append(token)
    return tokens

all_clients = []

class SelfBot(discord.Client):
    def __init__(self, is_controller=False, **kwargs):
        super().__init__(**kwargs)
        self.is_controller = is_controller
        self.desired_channels = {}
        self.voice_locks = {}

    async def on_ready(self):
        if self.is_controller:
            await self.setup_commands()

    async def setup_commands(self):
        if not self.is_controller:
            return
        from discord.ext import commands
        bot = commands.Bot(command_prefix=COMMAND_PREFIX, self_bot=True, help_command=None)

        @bot.command(name="join")
        async def join_cmd(ctx, channel_id: int):
            if ctx.author.id != OWNER_ID or ctx.guild is None:
                return
            try:
                channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    return
            except Exception:
                return
            for client in all_clients:
                client.desired_channels[ctx.guild.id] = channel_id
            await asyncio.gather(
                *(connect_client(c, channel_id) for c in all_clients),
                return_exceptions=True
            )

        @bot.command(name="disconnect")
        async def disconnect_cmd(ctx):
            if ctx.author.id != OWNER_ID or ctx.guild is None:
                return
            await asyncio.gather(
                *(disconnect_client(c, ctx.guild.id) for c in all_clients),
                return_exceptions=True
            )

        @self.event
        async def on_message(message):
            if message.author == self.user:
                await bot.process_commands(message)

        await bot.start(self.http.token, reconnect=True)

async def connect_client(client, channel_id):
    try:
        if not client.is_ready():
            await asyncio.wait_for(client.wait_until_ready(), timeout=30)
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return
        guild_id = channel.guild.id
        lock = client.voice_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            voice = discord.utils.get(client.voice_clients, guild=channel.guild)
            if voice and voice.is_connected():
                if voice.channel.id != channel.id:
                    await voice.move_to(channel)
            else:
                await channel.connect(self_mute=True, self_deaf=True, timeout=30, reconnect=True)
            client.desired_channels[guild_id] = channel.id
    except Exception:
        pass

async def disconnect_client(client, guild_id):
    try:
        client.desired_channels.pop(guild_id, None)
        guild = client.get_guild(guild_id)
        if guild:
            voice = discord.utils.get(client.voice_clients, guild=guild)
            if voice:
                await voice.disconnect(force=True)
    except Exception:
        pass

def make_watchdog(client):
    async def watchdog():
        while not client.is_closed():
            await asyncio.sleep(15)
            if not client.is_ready():
                continue
            for guild_id, channel_id in list(client.desired_channels.items()):
                guild = client.get_guild(guild_id)
                voice = discord.utils.get(client.voice_clients, guild=guild) if guild else None
                if voice is None or not voice.is_connected():
                    asyncio.create_task(connect_client(client, channel_id))
    return watchdog

def make_voice_handler(client):
    async def on_voice_state_update(member, before, after):
        if member.id == client.user.id and after.channel is None and before.channel is not None:
            channel_id = client.desired_channels.get(member.guild.id)
            if channel_id:
                asyncio.create_task(connect_client(client, channel_id))
    return on_voice_state_update

async def main():
    global all_clients
    if OWNER_ID == 0:
        return
    tokens = get_selfbot_tokens()
    if not tokens:
        return
    all_clients = [SelfBot(is_controller=(i == 0)) for i in range(len(tokens))]
    for client in all_clients:
        client.desired_channels = {}
        client.voice_locks = {}
        client.reconnect_watchdog = asyncio.create_task(make_watchdog(client)())
        client.on_voice_state_update = make_voice_handler(client)
    tasks = []
    for client, token in zip(all_clients, tokens):
        tasks.append(asyncio.create_task(client.start(token, reconnect=True)))
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        pass
