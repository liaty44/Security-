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

# Enable Server Members Intent and Presence Intent in Discord Developer Portal.
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.reactions = True
intents.presences = True
bot = commands.Bot(command_prefix="!", intents=intents)

db = sqlite3.connect(DB_PATH)
db.execute("""CREATE TABLE IF NOT EXISTS verification_messages (
    message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL
)""")
db.execute("""CREATE TABLE IF NOT EXISTS vanity_settings (
    guild_id INTEGER PRIMARY KEY, role_id INTEGER NOT NULL, status_text TEXT NOT NULL
)""")
db.commit()


def get_verify_role_id(message_id):
    row = db.execute("SELECT role_id FROM verification_messages WHERE message_id = ?", (message_id,)).fetchone()
    return row[0] if row else None


def member_has_custom_status(member, wanted_text):
    wanted = wanted_text.strip().casefold()
    return any(
        isinstance(activity, discord.CustomActivity)
        and (activity.name or "").strip().casefold() == wanted
        for activity in member.activities
    )


async def sync_vanity_role(member):
    if member.bot:
        return
    setting = db.execute(
        "SELECT role_id, status_text FROM vanity_settings WHERE guild_id = ?",
        (member.guild.id,)
    ).fetchone()
    if not setting:
        return
    role_id, status_text = setting
    role = member.guild.get_role(role_id)
    if role is None:
        return

    should_have = member_has_custom_status(member, status_text)
    has_role = role in member.roles
    try:
        if should_have and not has_role:
            await member.add_roles(role, reason="Matching custom status")
        elif not should_have and has_role:
            await member.remove_roles(role, reason="Custom status no longer matches")
    except discord.Forbidden:
        print("Vanity role update blocked: check Manage Roles and role hierarchy.")
    except discord.HTTPException as exc:
        print(f"Vanity role update failed: {exc}")


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Logged in as {bot.user} | Synced {len(synced)} slash commands")
    except Exception as exc:
        print(f"Command sync failed: {exc}")


# /verify — admin only
@bot.tree.command(name="verify", description="Post a reaction-based verification message.")
@app_commands.describe(role="Role members receive after reacting.")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def verify(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admins only.", ephemeral=True)
    guild = interaction.guild
    me = guild.me
    if role.is_default() or role.managed:
        return await interaction.response.send_message("❌ Choose a normal server role.", ephemeral=True)
    if me.top_role <= role:
        return await interaction.response.send_message("❌ Move my bot role above the selected role.", ephemeral=True)
    perms = me.guild_permissions
    if not (perms.manage_roles and perms.add_reactions and perms.read_message_history):
        return await interaction.response.send_message(
            "❌ I need Manage Roles, Add Reactions and Read Message History.", ephemeral=True
        )

    embed = discord.Embed(title="VERIFICATION", description="React down below to verify.", color=discord.Color.blurple())
    embed.set_footer(text="React with ✅ to receive the verification role.")
    await interaction.response.send_message("✅ Verification message created.", ephemeral=True)
    message = await interaction.channel.send(embed=embed)
    await message.add_reaction(VERIFY_EMOJI)
    db.execute(
        "INSERT OR REPLACE INTO verification_messages (message_id, guild_id, role_id) VALUES (?, ?, ?)",
        (message.id, guild.id, role.id)
    )
    db.commit()


async def update_member_role(payload, add):
    if payload.guild_id is None or str(payload.emoji) != VERIFY_EMOJI:
        return
    role_id = get_verify_role_id(payload.message_id)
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
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"Verification role update failed: {exc}")


@bot.event
async def on_raw_reaction_add(payload):
    await update_member_role(payload, True)


@bot.event
async def on_raw_reaction_remove(payload):
    await update_member_role(payload, False)


# /vc — admin only
@bot.tree.command(name="vc", description="Make the bot join and stay in a voice channel.")
@app_commands.describe(channel="Voice channel the bot should join.")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def vc(interaction: discord.Interaction, channel: discord.VoiceChannel):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admins only.", ephemeral=True)
    if not channel.permissions_for(interaction.guild.me).connect:
        return await interaction.response.send_message("❌ I need Connect permission there.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        voice = interaction.guild.voice_client
        if voice and voice.is_connected():
            if voice.channel.id != channel.id:
                await voice.move_to(channel)
        else:
            await channel.connect(reconnect=True, self_deaf=True)
        await interaction.followup.send(f"✅ Connected to **{channel.name}**.", ephemeral=True)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"❌ Couldn't join: {exc}", ephemeral=True)


# /vanity — admin only; exact custom status match, case-insensitive
@bot.tree.command(name="vanity", description="Give a role while a member uses the matching custom status.")
@app_commands.describe(role="Role to give.", status="Exact custom status text to match.")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def vanity(
    interaction: discord.Interaction,
    role: discord.Role,
    status: app_commands.Range[str, 1, 128]
):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Admins only.", ephemeral=True)
    guild = interaction.guild
    me = guild.me
    if role.is_default() or role.managed:
        return await interaction.response.send_message("❌ Choose a normal server role.", ephemeral=True)
    if me.top_role <= role:
        return await interaction.response.send_message("❌ Move my bot role above the selected role.", ephemeral=True)
    if not me.guild_permissions.manage_roles:
        return await interaction.response.send_message("❌ I need Manage Roles permission.", ephemeral=True)

    status_text = status.strip()
    if not status_text:
        return await interaction.response.send_message("❌ Status cannot be empty.", ephemeral=True)

    db.execute(
        "INSERT OR REPLACE INTO vanity_settings (guild_id, role_id, status_text) VALUES (?, ?, ?)",
        (guild.id, role.id, status_text)
    )
    db.commit()
    await interaction.response.send_message(
        f"✅ Vanity role configured!\n**Role:** {role.mention}\n"
        f"**Required custom status:** `{status_text}`\n"
        "Matching members get the role; changing or removing the status removes it.",
        ephemeral=True
    )
    # Re-check currently cached members; future changes are handled by on_presence_update.
    for member in guild.members:
        await sync_vanity_role(member)


@bot.event
async def on_presence_update(before, after):
    await sync_vanity_role(after)


# Render Web Service dummy port / health endpoint
async def health(request):
    return web.Response(text="Verification, voice and vanity bot is running.")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"Health server listening on {port}")


async def main():
    await start_web_server()
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
