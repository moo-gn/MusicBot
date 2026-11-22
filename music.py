# This example requires the 'message_content' privileged intent to function.

import asyncio
import logging
import random
import time
import yt_dlp as youtube_dl
from discord.ext import commands
from discord.ext.commands import Context
from dataBase import db_add_song, random_songs, artist_songs, blacklist, get_blacklist
import embeds as qb
from embed_paginator import Paginator
from ytdlpSource import YTDLPSource
from search_yt import search
from lyricsgenius import Genius
from genius_search import smart_clean_lyrics, chunk_lyrics

log = logging.getLogger("musicbot.music")

# A track that ends this fast did not really play: ffmpeg failing to open
# the stream is reported to us as a normal end-of-song.
MIN_PLAYBACK_SECONDS = 5
# Suppress noise about console usage from errors
# youtube_dl.utils.bug_reports_message = lambda: ''
#excluded_terms=['spotify', 'top hits', 'Release Calendar', 'Best Songs', 'Genius Picks']

class Music(commands.Cog):
    def __init__(self, bot, GENIUS_TOKEN):
        self.bot = bot
        self.genius: Genius = Genius(access_token=GENIUS_TOKEN, timeout=5, retries=2, remove_section_headers=True, skip_non_songs=True, 
                                     excluded_terms=['spotify', 'top hits', 'Release Calendar', 'Best Songs', 'Genius Picks'])
        self.queue = []
        self.now_playing = []
        self.loop = False
        self.auto_play = False
        self.is_playing = False
        self._song_started = 0.0
        self._skip_requested = False
        self._prefetch = None        # (link, data) for the song at the head of the queue
        self._prefetch_task = None

    @commands.command(aliases=['j'])
    async def join(self, ctx : Context):
        """Joins a voice channel"""

        if ctx.voice_client is None and ctx.author.voice is None:
            return await ctx.send(embed=qb.send_msg('Please join a voice channel first!'))
        
        if ctx.voice_client is not None:
            return await ctx.voice_client.move_to(ctx.author.voice.channel)

        await ctx.author.voice.channel.connect()

    @commands.command(aliases=["p"])
    async def play(self, ctx:Context, *, query):
        """Search yt and streams it"""
        async with ctx.typing():
            info = await search(query)
            loop_tag = " 🔁" if self.loop else ""
            
            if not self.is_playing:
                self.is_playing = True
                try:
                    player = await YTDLPSource.from_url(info[1], loop=self.bot.loop)
                    ctx.voice_client.play(player, after=lambda error: self._on_song_end(ctx, error))
                    self._song_started = time.monotonic()
                    self._schedule_prefetch()
                except Exception:
                    # The flag must never stay set on a failure: every later
                    # request would be queued and nothing would ever fetch again.
                    self.is_playing = False
                    log.exception("could not start '%s' (%s)", info[0], info[1])
                    await ctx.send(embed=qb.send_msg(f"Couldn't start **{info[0]}** - try again"))
                    return
                await ctx.send(embed=qb.send_msg(f'Now playing: **{info[0]}** {loop_tag}'))
                self.now_playing = [info[0],info[1]]
                await db_add_song(song=info[0], link=info[1])

                if self.loop:
                    self.queue.append([info[0],info[1]])

            else:
                self.queue.append([info[0],info[1]])
                self._schedule_prefetch()
                await ctx.send(embed=qb.send_msg(f'Added **{info[0]}** to queue {loop_tag}'))
            

    def _on_song_end(self, ctx: Context, error=None):
        """`after=` callback. Runs on the audio thread, so it must not block."""
        if error:
            log.error("ffmpeg playback error: %r", error)

        played = time.monotonic() - self._song_started if self._song_started else None
        skipped, self._skip_requested = self._skip_requested, False
        self._song_started = 0.0

        voice = ctx.voice_client
        if (not skipped and played is not None and played < MIN_PLAYBACK_SECONDS
                and self.now_playing and voice is not None and voice.is_connected()):
            # ffmpeg exiting straight away is handed to us as a normal
            # end-of-song, so a dead stream url looks like a one second track.
            # Diagnostics only - short songs are legitimate, so this never
            # changes what plays next.
            log.warning("'%s' ended after %.1fs - check for a dead stream url",
                        self.now_playing[0], played)

        future = asyncio.run_coroutine_threadsafe(self.play_after(ctx), self.bot.loop)
        # A concurrent.futures.Future never reports an unretrieved exception,
        # so without this callback every failure in play_after is invisible.
        future.add_done_callback(self._report_play_after)

    def _schedule_prefetch(self):
        """Extract the next song while the current one plays, so the handover is
        instant. The cache is keyed by link, so a reshuffled queue simply misses
        and falls back to a normal fetch - there is nothing to invalidate."""
        if self._prefetch_task and not self._prefetch_task.done():
            return
        if not self.queue:
            return
        link = self.queue[0][1]
        if self._prefetch and self._prefetch[0] == link:
            return
        self._prefetch_task = self.bot.loop.create_task(self._prefetch_next(link))

    async def _prefetch_next(self, link):
        try:
            data = await YTDLPSource.fetch_data(link, loop=self.bot.loop)
        except Exception:
            # Nothing to recover: the real fetch will report it properly.
            log.warning("prefetch failed for %s", link, exc_info=True)
            return
        self._prefetch = (link, data)
        log.debug("prefetched '%s'", data.get('title'))

    async def _make_player(self, link):
        if self._prefetch and self._prefetch[0] == link:
            data, self._prefetch = self._prefetch[1], None
            log.debug("using prefetched stream for %s", link)
            return YTDLPSource.from_data(data)
        return await YTDLPSource.from_url(link, loop=self.bot.loop)

    def _report_play_after(self, future):
        try:
            future.result()
        except Exception:
            log.exception("play_after failed")

    async def play_after(self, ctx: Context):
        try:
            await self._play_after(ctx)
        except Exception:
            self.is_playing = False
            voice = ctx.voice_client
            if voice is None or not voice.is_connected():
                # Pulled out of voice mid-handover. Not a fault, and the queue
                # has already been cleared by on_voice_state_update.
                log.info("stopped: no longer connected to voice")
                return
            log.exception("play_after failed; releasing the playing flag")
            try:
                await ctx.send(embed=qb.send_msg(
                    "Something went wrong picking the next song - use `.p` to start again"))
            except Exception:
                log.exception("could not report the play_after failure to the channel")

    async def _play_after(self, ctx:Context):
        async with ctx.typing():
            if self.queue:
                self.is_playing = True
                song = self.queue.pop(0)
                if self.loop:
                    self.queue.append(song)
                try:
                    player = await self._make_player(song[1])
                except (youtube_dl.utils.DownloadError, asyncio.TimeoutError):
                    log.warning("fetch failed for '%s' (%s)", song[0], song[1], exc_info=True)
                    await ctx.send(embed=qb.send_msg(f"'**{song[0]}**' is unavailable retrying with another song!"))
                    song = await random_songs(ctx, 1)
                    if not song:
                        self.is_playing = False
                        return
                    self.queue.extend(song)
                    return await self.play_after(ctx)
                
                ctx.voice_client.play(player, after=lambda error: self._on_song_end(ctx, error))
                self._song_started = time.monotonic()
                self._schedule_prefetch()
                loop_tag = " 🔁" if self.loop else ""
                autoplay_tag = " 🤖" if self.auto_play else ""
                await ctx.send(embed=qb.send_msg(f'Now playing: **{song[0]}** {autoplay_tag}{loop_tag}'))
                self.now_playing = song
                await db_add_song(song=song[0], link=song[1])

            elif self.auto_play:
                song = await random_songs(ctx, 1)
                if not song:
                    # database unreachable - stop instead of recursing forever
                    self.is_playing = False
                    return
                self.queue.extend(song)
                await self.play_after(ctx)
            else:
                self.is_playing = False

            
    @commands.command(aliases=["pn"])
    async def playnext(self, ctx, *, query):
        """Plays a song next (adds it to the top of the queue)"""
        async with ctx.typing():
            if not self.is_playing:
                return await ctx.send(embed=qb.send_msg(f'Nothing is playing'))

            info = await search(query)
            self.queue.insert(0, info)
            self._schedule_prefetch()

            await ctx.send(embed=qb.send_msg(f'**{info[0]}** will play next'))

    @commands.command(aliases=['s'])
    async def skip(self, ctx: Context):
        """
      Skips the current song
      """
        if not ctx.voice_client.is_playing():
            return await ctx.send(embed=qb.send_msg("Nothing is playing right now."))
        
        await ctx.send(embed=qb.send_msg('Skipped!'))
        self._skip_requested = True
        ctx.voice_client.stop()

    @commands.command()
    async def loop(self, ctx: Context):
        """
        Toggles loop mode
      """
        self.loop = not self.loop
        await ctx.send(embed=qb.send_msg("Queue loop turned {status}".format(status="on 🔁" if self.loop else "off ▶️")))
        if self.loop and ctx.voice_client.is_playing():
            self.queue.append(self.now_playing)
        if not self.loop and self.queue and self.now_playing == self.queue[0]:
            self.queue.pop(0)

    @commands.command(aliases=['queue','q'])
    async def list(self, ctx: Context):
        """
      Shows the current music queue as an embed in discord
      """
        async with ctx.typing():
            loop_tag = " 🔁" if self.loop else ""
            await ctx.send(embed=qb.c_playing(f'{self.now_playing[0]} {loop_tag}'))
            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.command(aliases=['clr'])
    async def clear(self, ctx: Context):
        """
        Clears the queue
        """
        self.queue.clear()
        await ctx.send(embed=qb.send_msg('Cleared the queue!'))

    @commands.command(aliases=['c'])
    async def current(self, ctx: Context):
        """
        Prints the song that is currently playing.
        """
        await ctx.send(embed=qb.send_msg(self.now_playing[0]))

    @commands.command(aliases=['r', 'rm'])
    async def remove(self, ctx: Context , *, message: str):
        """
        Removes song from the queue by index
        """
        try:
            song = self.queue.pop(int(message)-1)
            await ctx.send(embed=qb.removed_song(song[0]))
        except (IndexError, ValueError):
            await ctx.send(embed=qb.send_msg("Give me a position in the queue, like `.rm 3`"))

    @commands.command(aliases=['ps'])
    async def playskip(self, ctx: Context, *, message: str):
        """
        Playskips to a specific song in the queue
        """
        try:
            song = self.queue.pop(int(message)-1)
            self.queue.insert(0, song)
            await ctx.send(embed=qb.send_msg(f"Skipped to {int(message)}. **{song[0]}**!"))
            self._skip_requested = True
            ctx.voice_client.stop()
        except Exception as e:
            print(f"⚠️ Error: {e}")
    
    @commands.command()
    async def shuffle(self, ctx):
        """Shuffles the current queue"""
        if not self.queue:
            return await ctx.send(embed=qb.send_msg("There is no current queue"))

        random.shuffle(self.queue)
        await ctx.send(embed=qb.send_msg("Queue shuffled!"))
        await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.command(aliases=['stop', 'hold'])
    async def pause(self, ctx: Context):
        """
        Pauses audio playing
        """
        await ctx.send(embed=qb.send_msg('Stopped playing')) 
        ctx.voice_client.pause()

    @commands.command(aliases=['continue'])
    async def resume(self, ctx: Context):
        """
        Resumes audio playing
        """
        await ctx.send(embed=qb.send_msg('Resumed playing'))
        ctx.voice_client.resume()

    @commands.command()
    async def prandy(self, ctx: Context, message: str = None):
        """
        Play random songs   
        """
        async with ctx.typing():
            data = await random_songs(ctx, amount=int(message) if message else 5)
            # Add the music
            self.queue.extend(data)
            if not self.is_playing:
                await self.play_after(ctx)
            
            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.command()
    async def partist(self, ctx: Context, *, message: str):
        """
        Play song from specific artist chosen by the user
        """
        async with ctx.typing():
            data = await artist_songs(ctx, message)
            # Add the music
            self.queue.extend(data)
            if not self.is_playing:
                await self.play_after(ctx)

            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.command(aliases=['ap'])
    async def autoplay(self, ctx: Context, message: str = None):
        """
        Play random songs when queue is empty forever   
        """
        async with ctx.typing():
            self.auto_play = not self.auto_play
            await ctx.send(embed=qb.send_msg("Autoplay turned {status}".format(status="on 🤖" if self.auto_play else "off ▶️")))
            if not self.is_playing:
                await self.play_after(ctx)

    @commands.command(aliases=['B'])
    async def blacklist(self, ctx: Context, *args):
        """
        add argument or current song to blacklist   
        """
        async with ctx.typing():
            if args:
                song = ' '.join(args)
            elif self.now_playing:
                song = self.now_playing[0]
            else:
                await ctx.send(embed=qb.send_msg(f"Nothing is playing and no argument!"))
                return
            await blacklist(ctx, song)

    @commands.command(aliases=['BL', 'gb'])
    async def getblacklist(self, ctx: Context):
        """
        display the full blacklist   
        """
        async with ctx.typing():
            data = await get_blacklist(ctx)
            await ctx.send(embed=qb.queue_list(data, title="BlackList:"), view = Paginator(data, qb.queue_list) if len(data)> 25 else None)

    
    @commands.command(aliases=['ly'])
    async def lyrics(self, ctx:Context, *, query: str = None):

        async with ctx.typing():
            if not query:
                if self.is_playing:
                    query = self.now_playing[0]
                else:
                    await ctx.send(embed=qb.send_msg('No song is currently playing'))
                    return
                
            def fetch_lyrics():
                song = self.genius.search_song(query.split('(', 1)[0].split('[', 1)[0])
                return (song.lyrics, song.full_title) if song else (None ,None)
            
            lyrics_text, title = await asyncio.to_thread(fetch_lyrics)

            if not lyrics_text:
                await ctx.send(embed=qb.send_msg("Lyrics not found."))
                return

            # Split and send the lyrics in chunks (Discord limit = 2000 characters)
            cleaned_lyrics = smart_clean_lyrics(lyrics_text)
            chunks = chunk_lyrics(cleaned_lyrics)

            await ctx.send(embed=qb.lyric_embed(chunks, title=title), 
                           view = Paginator(chunks, qb.lyric_embed, per_page=1, title=title) if len(chunks)> 1 else None)

    @commands.command()
    async def leave(self, ctx):
        """Stops and disconnects the bot from voice"""

        # Leaving on purpose is an immediate reset - no waiting on the
        # voice state handler to decide whether the drop was real.
        self.queue.clear()
        self.is_playing = False
        self._prefetch = None
        await ctx.voice_client.disconnect()

    #precondition checks

    @play.before_invoke
    @playnext.before_invoke
    @remove.before_invoke
    @skip.before_invoke
    @clear.before_invoke
    @playskip.before_invoke
    @shuffle.before_invoke
    @pause.before_invoke
    @resume.before_invoke
    @leave.before_invoke
    @prandy.before_invoke
    @partist.before_invoke
    @blacklist.before_invoke
    @autoplay.before_invoke
    async def ensure_voice(self, ctx):
        if ctx.voice_client is None:
            if ctx.author.voice:
                await ctx.author.voice.channel.connect()
            else:
                await ctx.send(embed=qb.send_msg("You are not connected to a voice channel."))
                raise commands.CommandError("User not connected to a voice channel.")

    @list.before_invoke
    @remove.before_invoke
    @clear.before_invoke
    @shuffle.before_invoke
    @playskip.before_invoke  
    async def ensure_queue_not_empty(self, ctx):
        if not self.queue:
            await ctx.send(embed=qb.send_msg("There is no current queue"))
            raise commands.CommandError("Queue is empty.")


