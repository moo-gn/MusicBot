import asyncio
import logging
import os

import discord
from discord.ext import commands

import embeds as qb
from bot_logging import asyncio_exception_handler, setup_logging
from music import Music

setup_logging()
log = logging.getLogger('musicbot')

bot = commands.Bot(command_prefix='.',
                      intents = discord.Intents.all(),
                      case_insensitive = True,
                      description='Gamer Nation music discord bot',
)

import sys
sys.path.append("..")
import credentials

#Put your bot token here 
# Rhythm is the real bot. MUSICBOT_TOKEN names another token in credentials
# (e.g. Music_Test) to run a different bot from the same code.
TOKEN = getattr(credentials, os.getenv('MUSICBOT_TOKEN', 'Rhythm'))
GENIUS_TOKEN = credentials.Genius

async def main():
    asyncio.get_running_loop().set_exception_handler(asyncio_exception_handler)
    async with bot:
      await bot.add_cog(Music(bot, GENIUS_TOKEN))
      await bot.start(TOKEN)

async def setup_hook():
    # Registers the hybrid commands as slash commands. Runs once per start,
    # after login and before the gateway connects; text commands work even
    # if it fails.
    try:
        synced = await bot.tree.sync()
        log.info('synced %d slash commands', len(synced))
    except Exception:
        log.exception('slash command sync failed; text commands still work')

bot.setup_hook = setup_hook

@bot.event
async def on_ready():
    log.info('Logged in as %s (ID: %s)', bot.user, bot.user.id)
    log.info('------')

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    # A text command wraps the real exception once; a slash command wraps it
    # twice (HybridCommandError -> app_commands.CommandInvokeError -> it).
    original = error
    while getattr(original, "original", None) is not None:
        original = original.original
    # search_yt raises LookupError when youtube returns no usable result.
    if isinstance(original, LookupError):
        log.info("no search result for %r", original.args[0] if original.args else "?")
        await ctx.send(embed=qb.send_msg(
            f"Couldn't find anything on YouTube for **{original.args[0] if original.args else '?'}**"))
        return
    # The before_invoke guards raise CommandError on purpose - not a fault.
    if type(error) is commands.CommandError:
        log.info("command '%s' stopped: %s", ctx.command, error)
        return
    log.error("command '%s' failed", ctx.command, exc_info=error)
    # A failed text command has always stayed quiet, but a slash command left
    # unanswered sits on "thinking..." forever.
    if ctx.interaction is not None:
        try:
            await ctx.send(embed=qb.send_msg("Something went wrong with that command"))
        except Exception:
            log.exception("could not report the failure to the slash command")

@bot.event
async def on_error(event, *args, **kwargs):
    log.exception('unhandled error in event %s', event)

@bot.event
async def on_voice_state_update(member, before, after):
  # NOTE: if the last listener's client drops for a second this reads as
  # "everyone left" and disconnects, which clears the queue below. Also
  # x.channel can be None mid-disconnect. Neither has actually bitten us,
  # so it is left alone - a re-check after a few seconds would cover both.
  if before.channel and not after.channel and not member.bot:
    x = member.guild.voice_client
    if x is None:
      return
    for y in x.channel.members:
      if not y.bot:
        return
    await x.disconnect()
  if member.id == bot.user.id and before.channel and not after.channel:
          # Only react to *this* bot leaving. The short wait is just so a
          # forced move or a failed voice handshake that reconnects on its own
          # does not cost a 50 song queue; a real disconnect still resets
          # within ~2s, which is the point of pulling the bot out by hand.
          for _ in range(4):
              await asyncio.sleep(0.5)
              voice = member.guild.voice_client
              if voice is not None and voice.is_connected():
                  log.info('voice came back; keeping the queue')
                  return
          log.info('bot left voice; clearing queue')
          music_cog = bot.get_cog("Music")
          if music_cog:
              music_cog.is_playing = False
              music_cog.queue = []

asyncio.run(main())
