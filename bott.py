import asyncio
import logging
import os
import discord
from discord.ext import commands

# ==========================================
# CONFIGURATION
# ==========================================
OWNER_ID = int(os.getenv("OWNER_ID", "0")) 
COMMAND_PREFIX = "."
MAX_SELFBOTS = 10 
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("vc-selfbot")

def get_selfbot_tokens():
    tokens = []
    for i in range(1, MAX_SELFBOTS + 1):
        token = os.getenv(f"SELFBOT_TOKEN_{i}", "").strip()
        if token:
            tokens.append(token)
    return tokens

class SelfBotWorker(discord.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.desired_channels = {}
        self.voice_locks = {}
        self.reconnect_tasks = {}

class SelfbotController(commands.Bot):
    def __init__(self, clients):
        super().__init__(command_prefix=COMMAND_PREFIX, help_command=None, self_bot=True)
        self.clients = clients

    async def on_ready(self):
        log.info(f"Controller ready as {self.user}")

async def connect_client(client, channel_id):
    try:
        # LOG PARA MALAMAN NATIN KUNG NAKIKITA BA YUNG CHANNEL
        log.info(f"[{client.user}] Attempting to join channel {channel_id}...")
        
        await asyncio.wait_for(client.wait_until_ready(), timeout=30)
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            log.warning(f"[{client.user}] Channel {channel_id} is NOT a Voice Channel!")
            return f"{client.user}: not a VC"

        lock = client.voice_locks.setdefault(channel.guild.id, asyncio.Lock())
        async with lock:
            voice = discord.utils.get(client.voice_clients, guild=channel.guild)
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id != channel.id:
                    await voice.move_to(channel)
            else:
                await channel.connect(self_mute=True, self_deaf=True, timeout=30, reconnect=True)
            client.desired_channels[channel.guild.id] = channel.id
            
        log.info(f"[{client.user}] Successfully joined VC!")
        return None
    except Exception as exc:
        log.error(f"[{client.user}] Join failed: {exc}")
        return str(exc)

async def disconnect_client(client, guild_id):
    try:
        client.desired_channels.pop(guild_id, None)
        task = client.reconnect_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()
        guild = client.get_guild(guild_id)
        if guild:
            voice = discord.utils.get(client.voice_clients, guild=guild)
            if voice:
                await voice.disconnect(force=True)
        return None
    except Exception as exc:
        log.warning(f"Disconnect failed for {client.user}: {exc}")
        return str(exc)

async def main():
    if OWNER_ID == 0:
        log.error("I-set mo muna ang OWNER_ID sa Railway Variables!")
        return

    selfbot_tokens = get_selfbot_tokens()
    if not selfbot_tokens:
        log.error("Walang SELFBOT_TOKEN na nakita sa environment!")
        return

    selfbots = [SelfBotWorker() for _ in selfbot_tokens]
    controller = SelfbotController(selfbots)
    all_clients = [controller, *selfbots[1:]] 
    
    for client in all_clients:
        client.desired_channels = {}
        client.voice_locks = {}
        client.reconnect_tasks = {}

        async def watchdog(client=client):
            while not client.is_closed():
                await asyncio.sleep(15)
                if not client.is_ready(): continue
                for guild_id, channel_id in list(client.desired_channels.items()):
                    guild = client.get_guild(guild_id)
                    voice = discord.utils.get(client.voice_clients, guild=guild) if guild else None
                    if voice is None or not voice.is_connected():
                        asyncio.create_task(connect_client(client, channel_id))

        client.reconnect_watchdog = asyncio.create_task(watchdog())
        
        async def on_voice_state_update(member, before, after, client=client):
            if client.user and member.id == client.user.id and after.channel is None:
                channel_id = client.desired_channels.get(member.guild.id)
                if channel_id:
                    asyncio.create_task(connect_client(client, channel_id))
        
        client.on_voice_state_update = on_voice_state_update

    @controller.command(name="join")
    async def join(ctx, channel_id: int):
        # LOG PARA MALAMAN NATIN KUNG NAKARATING YUNG COMMAND
        log.info(f"Received .join command from {ctx.author} (ID: {ctx.author.id})")
        
        if ctx.author.id != OWNER_ID:
            log.warning(f"Unauthorized command attempt by {ctx.author.id}. Ignoring.")
            return
        if ctx.guild is None:
            log.warning("Command was not sent in a server.")
            return

        log.info(f"OWNER COMMAND: Initiating join for {channel_id}...")
        
        try:
            channel = controller.get_channel(channel_id) or await controller.fetch_channel(channel_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                log.warning("Target ID is not a voice channel.")
                return
        except Exception as e:
            log.error(f"Could not find channel: {e}")
            return

        for client in all_clients:
            client.desired_channels[ctx.guild.id] = channel_id

        await asyncio.gather(*(connect_client(c, channel_id) for c in all_clients))
        log.info("Join sequence complete.")

    @controller.command(name="disconnect")
    async def disconnect(ctx):
        log.info(f"Received .disconnect command from {ctx.author}")
        if ctx.author.id != OWNER_ID:
            return
        if ctx.guild is None:
            return

        log.info("OWNER COMMAND: Disconnecting all...")
        await asyncio.gather(*(disconnect_client(c, ctx.guild.id) for c in all_clients))
        log.info("Disconnect sequence complete.")

    tasks = []
    tasks.append(asyncio.create_task(controller.start(selfbot_tokens[0], reconnect=True)))
    
    for i, (client, token) in enumerate(zip(selfbots[1:], selfbot_tokens[1:]), start=2):
        tasks.append(asyncio.create_task(client.start(token, reconnect=True)))

    await asyncio.gather(*tasks)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.exception("Fatal error")