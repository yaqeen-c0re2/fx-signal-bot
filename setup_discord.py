#!/usr/bin/env python3
"""
OPTIONAL one-time helper: uses a Discord *bot* to create the signals channel
in your new server and generate the webhook URL for you.

  pip install discord.py
  set DISCORD_BOT_TOKEN=...   (Windows)   /   export DISCORD_BOT_TOKEN=...   (Mac/Linux)
  set GUILD_ID=...            (your server ID)
  python setup_discord.py

Afterwards the bot is no longer needed -- the webhook URL is all signal_bot.py uses.
"""
import os
import sys

import discord

TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")          # <- bot token (keep secret)
GUILD_ID = int(os.getenv("GUILD_ID", "0"))          # <- your server ID
CHANNEL_NAME = os.getenv("CHANNEL_NAME", "forex-signals")
CATEGORY_NAME = os.getenv("CATEGORY_NAME", "")      # optional, e.g. "TRADING"

if not TOKEN or not GUILD_ID:
    sys.exit("Set DISCORD_BOT_TOKEN and GUILD_ID first.")

client = discord.Client(intents=discord.Intents.default())


@client.event
async def on_ready():
    try:
        guild = client.get_guild(GUILD_ID)
        if guild is None:
            print("Bot is not in that server - re-check the invite and GUILD_ID.")
            return
        category = None
        if CATEGORY_NAME:
            category = discord.utils.get(guild.categories, name=CATEGORY_NAME) \
                or await guild.create_category(CATEGORY_NAME)
        channel = discord.utils.get(guild.text_channels, name=CHANNEL_NAME)
        if channel is None:
            channel = await guild.create_text_channel(
                CHANNEL_NAME, category=category, topic="USD/ZAR + EUR/USD day-trade signals")
            print(f"Created #{CHANNEL_NAME}")
        else:
            print(f"#{CHANNEL_NAME} already exists")
        hook = await channel.create_webhook(name="FX Signals")
        print("\nWEBHOOK URL (keep it secret):\n" + hook.url + "\n")
    finally:
        await client.close()


client.run(TOKEN)
