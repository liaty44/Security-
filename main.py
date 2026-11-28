import os
import sqlite3
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "verification.db")
VERIFY_EMOJI = "✅"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is missing.")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.reactions = True

bot = commands.Bot(command_prefix="!", intents=intents)

db = sqlite3.connect(DB_PATH)
db.execute("""
CREATE TABLE IF NOT EXISTS verification_messages (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL
)
""")
db.commit()


def get_role_id(message_id: int):
    row = db.execute(
        "SELECT role_id FROM verification_messages WHERE message_id = ?",
        (message_id,)
    ).fetchone()
    return row[0] if row else None


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Logged in as {bot.user} | Synced {len(synced)} slash command(s)")
    except Exception as exc:
        print(f"Slash command sync failed: {exc}")
    print("Verification bot is online.")


@bot.tree.command(name="verify", description="Post a reaction-based verification message.")
@app_commands.describe(role="The role members receive after reacting.")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def verify(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "❌ Only server administrators can use this command.",
            ephemeral=True
        )
        return

    guild = interaction.guild
    bot_member = guild.me

    if role.is_default() or role.managed:
        await interaction.response.send_message(
            "❌ Choose a normal server role, not @everyone or an integration-managed role.",
            ephemeral=True
        )
        return

    if bot_member.top_role <= role:
        await interaction.response.send_message(
            "❌ Move my bot role above the selected role in **Server Settings → Roles**, then try again.",
            ephemeral=True
        )
        return

    needed = (
        bot_member.guild_permissions.manage_roles
        and bot_member.guild_permissions.add_reactions
        and bot_member.guild_permissions.read_message_history
    )
    if not needed:
        await interaction.response.send_message(
            "❌ I need **Manage Roles**, **Add Reactions**, and **Read Message History** permissions.",
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title="VERIFICATION",
        description="React down below to verify.",
        color=discord.Color.blurple()
    )
    embed.set_footer(text="React with ✅ to receive the verification role.")

    await interaction.response.send_message("✅ Verification message created.", ephemeral=True)
    message = await interaction.channel.send(embed=embed)
    await message.add_reaction(VERIFY_EMOJI)

    db.execute(
        "INSERT OR REPLACE INTO verification_messages (message_id, guild_id, role_id) VALUES (?, ?, ?)",
        (message.id, guild.id, role.id)
    )
    db.commit()


async def update_member_role(payload: discord.RawReactionActionEvent, add: bool):
    if payload.guild_id is None or str(payload.emoji) != VERIFY_EMOJI:
        return

    role_id = get_role_id(payload.message_id)
    if role_id is None:
        return

    guild = bot.get_guild(payload.guild_id)
    if guild is None or (bot.user and payload.user_id == bot.user.id):
        return

    try:
        member = guild.get_member(payload.user_id) or await guild.fetch_member(payload.user_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return

    if member.bot:
        return

    role = guild.get_role(role_id)
    if role is None:
        return

    try:
        if add and role not in member.roles:
            await member.add_roles(role, reason="Reaction verification")
        elif not add and role in member.roles:
            await member.remove_roles(role, reason="Verification reaction removed")
    except discord.Forbidden:
        print(f"Missing permissions or role hierarchy issue for guild {guild.id}")
    except discord.HTTPException as exc:
        print(f"Could not update role: {exc}")


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    await update_member_role(payload, add=True)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    await update_member_role(payload, add=False)


@bot.tree.command(name="vc", description="Make the bot join and stay in a voice channel.")
@app_commands.describe(channel="The voice channel the bot should join.")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def vc(interaction: discord.Interaction, channel: discord.VoiceChannel):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "❌ Only server administrators can use this command.",
            ephemeral=True
        )
        return

    me = interaction.guild.me
    permissions = channel.permissions_for(me)
    if not permissions.connect:
        await interaction.response.send_message(
            "❌ I need the **Connect** permission in that voice channel.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    try:
        voice_client = interaction.guild.voice_client
        if voice_client and voice_client.is_connected():
            if voice_client.channel.id == channel.id:
                await interaction.followup.send(
                    f"✅ I'm already connected to **{channel.name}** and will stay there.",
                    ephemeral=True
                )
            else:
                await voice_client.move_to(channel)
                await interaction.followup.send(
                    f"✅ Moved to **{channel.name}**. I'll stay connected until the bot goes offline.",
                    ephemeral=True
                )
        else:
            await channel.connect(reconnect=True, self_deaf=True)
            await interaction.followup.send(
                f"✅ Joined **{channel.name}**. I'll stay connected until the bot goes offline.",
                ephemeral=True
            )
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ I can't join that channel. Check my **Connect** permission and the channel's permission overrides.",
            ephemeral=True
        )
    except discord.HTTPException as exc:
        await interaction.followup.send(
            f"❌ Discord couldn't connect me: {exc}",
            ephemeral=True
        )


# Render Web Service health-check endpoint (dummy web port).
async def health(request):
    return web.Response(text="Verification and voice bot is running.")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Health server listening on port {port}")


async def main():
    await start_web_server()
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
