# This example requires the 'message_content' privileged intent to function.

import asyncio
import logging
import random
import re
import time
from collections import deque
from typing import Optional

import discord
import yt_dlp as youtube_dl
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import Context
from dataBase import (db_add_song, db_log_event, db_listener_suggestions, db_suggestions,
                      db_has_liked, db_unlike, db_blacklisted_links, random_songs,
                      artist_songs, blacklist, get_blacklist, db_replace_link)
import embeds as qb
from embed_paginator import Paginator
from panel import NowPlayingPanel, ReplaceLink, rank_candidates
from ytdlpSource import (YTDLPSource, related_songs, search_videos, is_gone, playlist_id,
                         playlist_songs, PLAYLIST_LIMIT)
from search_yt import search
from lyricsgenius import Genius
from genius_search import smart_clean_lyrics, chunk_lyrics

log = logging.getLogger("musicbot.music")

# A track that ends this fast did not really play: ffmpeg failing to open
# the stream is reported to us as a normal end-of-song.
MIN_PLAYBACK_SECONDS = 5
# How long the suggestions wait for a song's audio to start before they
# fetch anything from YouTube anyway.
SUGGESTIONS_WAIT = 30
# A song that produced no audio at all - every stream open refused - gets
# this many more tries with a freshly extracted link before the queue moves on.
OPEN_RETRIES = 1
# Autoplay never picks one of the last AUTOPLAY_NO_REPEAT songs played.
AUTOPLAY_NO_REPEAT = 30
AUTOPLAY_LABEL = '🤖 autoplay'      # shown as "Requested by" on its picks
# Suppress noise about console usage from errors
# youtube_dl.utils.bug_reports_message = lambda: ''
#excluded_terms=['spotify', 'top hits', 'Release Calendar', 'Best Songs', 'Genius Picks']

# play_events titles are stored the way collect_plays_20260919 stored the
# history - emoji and symbols stripped - so a song keeps one name across the
# rebuilt rows and the live ones.
_TAGS = re.compile(r"[\U0001F000-\U0001FAFF☀-➿️‍]+")


try:
    from goggins import strokes_thumbnail      # delete goggins.py to turn it off
except ImportError:
    def strokes_thumbnail(title, data):
        return None, None


class _ChannelContext:
    """What playback needs from a ctx, bound to the channel instead of the
    command. Songs after the first are announced long after the command ran,
    and a slash command's ctx would send every one of them through its
    interaction - as replies to it, and as messages that stop being editable
    after 15 minutes. For a text command this is exactly what ctx did."""

    def __init__(self, ctx):
        self.guild = ctx.guild
        self.channel = ctx.channel

    @classmethod
    def for_interaction(cls, interaction):
        here = cls.__new__(cls)
        here.guild, here.channel = interaction.guild, interaction.channel
        return here

    @property
    def voice_client(self):
        return self.guild.voice_client if self.guild else None

    def send(self, *args, **kwargs):
        return self.channel.send(*args, **kwargs)

    def typing(self):
        return self.channel.typing()


async def _defer(ctx):
    """A slash command must answer within 3 seconds, and joining voice or
    searching takes longer, so it shows "thinking..." straight away. The
    guards below call this first because a command's own before_invoke runs
    ahead of cog_before_invoke. Does nothing for text commands."""
    if ctx.interaction is not None and not ctx.interaction.response.is_done():
        await ctx.interaction.response.defer()


class Music(commands.Cog):
    def __init__(self, bot, GENIUS_TOKEN):
        self.bot = bot
        self.genius: Genius = Genius(access_token=GENIUS_TOKEN, timeout=5, retries=2, remove_section_headers=True, skip_non_songs=True,
                                     excluded_terms=['spotify', 'top hits', 'Release Calendar', 'Best Songs', 'Genius Picks'])
        self.queue = []              # [title, link] or [title, link, requester or label]
        self.now_playing = []
        self.loop = False
        self.auto_play = False
        self.is_playing = False
        self._song_started = 0.0
        self._skip_requested = False
        self._prefetch = None        # (link, data) for the song at the head of the queue
        self._prefetch_task = None
        self._current_player = None  # the YTDLPSource playing now
        self._recent = deque(maxlen=AUTOPLAY_NO_REPEAT)   # (title, link) of songs started lately
        self._open_retries = 0       # fresh-link retries left for the current song
        self._panel = None           # the live NowPlayingPanel
        self._panel_msg = None       # the message it is attached to
        self._tasks = set()          # background work, held so it is not garbage collected
        self._like_lock = asyncio.Lock()   # a double click must not like a song twice

    async def cog_before_invoke(self, ctx):
        await _defer(ctx)

    @commands.hybrid_command(aliases=['j'])
    async def join(self, ctx : Context):
        """Joins a voice channel"""

        if ctx.voice_client is None and ctx.author.voice is None:
            return await ctx.send(embed=qb.send_msg('Please join a voice channel first!'))

        if ctx.voice_client is not None:
            await ctx.voice_client.move_to(ctx.author.voice.channel)
        else:
            await ctx.author.voice.channel.connect()

        # Text commands have always joined silently; a slash command must answer.
        if ctx.interaction is not None:
            await ctx.send(embed=qb.send_msg(f'Joined **{ctx.author.voice.channel.name}**'))

    @commands.hybrid_command(aliases=["p"])
    @app_commands.describe(query="What to search YouTube for, or a YouTube playlist link")
    async def play(self, ctx:Context, *, query: str):
        """Search yt and streams it"""
        async with ctx.typing():
            list_id = playlist_id(query)
            if list_id:
                return await self._queue_playlist(ctx, list_id)
            info = await search(query)
            song = [info[0], info[1], ctx.author]
            loop_tag = " 🔁" if self.loop else ""

            if not self.is_playing:
                self.is_playing = True
                await self._start_now(ctx, song, requested_by=ctx.author)

            else:
                self.queue.append(song)
                self._schedule_prefetch()
                msg = await ctx.send(embed=qb.send_msg(f'Added **{info[0]}** to queue {loop_tag}'))
                self._record(msg, 'queue', info[0], ctx.author)


    async def _queue_playlist(self, ctx, list_id):
        """`.p` with a YouTube playlist link: queues its songs in order,
        requested by whoever pasted it."""
        try:
            name, songs, total = await playlist_songs(list_id, self.bot.loop)
        except Exception:
            log.warning("could not read playlist %s", list_id, exc_info=True)
            return await ctx.send(embed=qb.send_msg("Couldn't read that playlist - is it private?"))
        if not songs:
            return await ctx.send(embed=qb.send_msg(f'**{name}** has nothing playable in it'))
        self.queue.extend([title, link, ctx.author] for title, link in songs)
        start = not self.is_playing
        if start:
            self.is_playing = True      # claimed before any await, as `.p` does
        loop_tag = " 🔁" if self.loop else ""
        capped = f' (the first {len(songs)} of {total})' if total and total > PLAYLIST_LIMIT else ''
        await ctx.send(embed=qb.send_msg(
            f'Added **{len(songs)}** songs from **{name}**{capped} to queue {loop_tag}'))
        if start:
            await self.play_after(ctx)
        else:
            self._schedule_prefetch()

    async def _start_now(self, ctx, song, requested_by):
        """Plays `song` straight away; the caller has already set is_playing,
        before any await, so a second request queues instead of racing. ctx
        posts the panel - for a command its own ctx, so a slash command's
        reply is the panel itself."""
        try:
            player = await YTDLPSource.from_url(song[1], loop=self.bot.loop)
            playback = _ChannelContext(ctx)
            ctx.voice_client.play(player, after=lambda error: self._on_song_end(playback, error))
            self._playing(player)
            self._schedule_prefetch()
        except Exception as error:
            # The flag must never stay set on a failure: every later
            # request would be queued and nothing would ever fetch again.
            self.is_playing = False
            log.exception("could not start '%s' (%s)", song[0], song[1])
            if is_gone(error):
                self._spawn(self._offer_replacement(_ChannelContext(ctx), song, "Couldn't start"))
            else:
                await ctx.send(embed=qb.send_msg(f"Couldn't start **{song[0]}** - try again"))
            return
        self.now_playing = song
        self._recent.append((song[0], song[1]))
        await self._announce(ctx, song, player, requested_by=requested_by)
        await db_add_song(song=song[0], link=song[1])

        if self.loop:
            self.queue.append(song)

    def _on_song_end(self, ctx, error=None):
        """`after=` callback. Runs on the audio thread, so it must not block."""
        if error:
            log.error("ffmpeg playback error: %r", error)

        played = time.monotonic() - self._song_started if self._song_started else None
        skipped, self._skip_requested = self._skip_requested, False
        self._song_started = 0.0

        voice = ctx.voice_client
        connected = voice is not None and voice.is_connected()
        player = self._current_player
        never_started = player is not None and not getattr(player, 'started', True)
        if not skipped and never_started and connected and self.now_playing and self._open_retries > 0:
            # Not one frame of audio: every attempt to open the stream was
            # refused. A song that played at all - however short - is never
            # repeated; this one never started, so it gets a fresh link.
            self._open_retries -= 1
            future = asyncio.run_coroutine_threadsafe(
                self._retry_song(ctx, self.now_playing), self.bot.loop)
            future.add_done_callback(self._report_play_after)
            return

        if (not skipped and played is not None and played < MIN_PLAYBACK_SECONDS
                and self.now_playing and connected):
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

    def _playing(self, player):
        """Bookkeeping for a song that has just been handed to the voice client."""
        self._current_player = player
        self._song_started = time.monotonic()
        self._open_retries = OPEN_RETRIES

    async def _retry_song(self, ctx, song):
        """One more try at a song whose stream was refused every time, with a
        freshly extracted link. Same song, same panel; if it still cannot be
        fetched the queue moves on as before."""
        log.warning("'%s' never started - the stream was refused; trying a fresh link", song[0])
        try:
            player = await YTDLPSource.from_url(song[1], loop=self.bot.loop)
            ctx.voice_client.play(player, after=lambda error: self._on_song_end(ctx, error))
        except Exception:
            log.warning("fresh link for '%s' failed too; moving on", song[0], exc_info=True)
            await self.play_after(ctx)
            return
        retries = self._open_retries
        self._playing(player)
        self._open_retries = retries        # the retry does not refill the budget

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

    async def play_after(self, ctx):
        if not isinstance(ctx, _ChannelContext):
            ctx = _ChannelContext(ctx)
        try:
            await self._play_after(ctx)
        except Exception:
            self.is_playing = False
            self._retire_panel()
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

    async def _play_after(self, ctx):
        async with ctx.typing():
            if self.queue:
                self.is_playing = True
                song = self.queue.pop(0)
                if self.loop:
                    self.queue.append(song)
                try:
                    player = await self._make_player(song[1])
                except (youtube_dl.utils.DownloadError, asyncio.TimeoutError) as error:
                    log.warning("fetch failed for '%s' (%s)", song[0], song[1], exc_info=True)
                    if self.loop:
                        # it would fail again every lap, adding a random song each time
                        self._drop_loop_copy(song)
                    if is_gone(error):
                        # The replacement offer stands in for it; no random filler.
                        self._spawn(self._offer_replacement(ctx, song, "Skipped"))
                        return await self.play_after(ctx)
                    await ctx.send(embed=qb.send_msg(f"'**{song[0]}**' is unavailable retrying with another song!"))
                    song = await random_songs(ctx, 1)
                    if not song:
                        self.is_playing = False
                        self._retire_panel()
                        return
                    self.queue.extend(song)
                    return await self.play_after(ctx)

                ctx.voice_client.play(player, after=lambda error: self._on_song_end(ctx, error))
                self._playing(player)
                self._schedule_prefetch()
                self.now_playing = song
                self._recent.append((song[0], song[1]))
                await self._announce(ctx, song, player)
                await db_add_song(song=song[0], link=song[1])

            elif self.auto_play:
                song = await self._autoplay_pick(ctx)
                if not song:
                    # nothing to go on (no history, no mix): the old random pick
                    song = await random_songs(ctx, 1)
                if not song:
                    # database unreachable - stop instead of recursing forever
                    self.is_playing = False
                    self._idle_panel()
                    return
                self.queue.extend(song)
                await self.play_after(ctx)
            else:
                self.is_playing = False
                self._idle_panel()

    # ------------------------------------------------------------------ panel

    async def _announce(self, ctx, song, player, requested_by=None):
        """Posts the now playing panel for `song`. `requested_by` is whoever
        asked for this exact play; it is None when the queue moved on by
        itself, which is how the rebuilt history in play_events records it.

        Never raises: the song is already playing, and a failure here must not
        reach the callers that release the playing flag on an exception."""
        requester = song[2] if len(song) > 2 else None
        tags = "  ".join(t for t, on in (("🔁 loop", self.loop), ("🤖 autoplay", self.auto_play)) if on)
        self._retire_panel()
        try:
            thumbnail, picture = strokes_thumbnail(song[0], player.data)
            embed = qb.now_playing(song[0], song[1], player.data.get('duration'), requester,
                                   thumbnail or player.data.get('thumbnail'), tags)
            view = NowPlayingPanel(self, song)
            extra = {'file': picture} if picture else {}
            msg = await ctx.send(embed=embed, view=view, **extra)
        except Exception:
            log.exception("could not post the now playing panel for '%s'", song[0])
            try:
                msg = await ctx.send(embed=qb.send_msg(f'Now playing: **{song[0]}**'))
            except Exception:
                log.exception("could not announce '%s' at all", song[0])
                return
            self._record(msg, 'play', song[0], requested_by)
            return
        self._panel, self._panel_msg = view, msg
        self._record(msg, 'play', song[0], requested_by)
        self._spawn(self._fill_suggestions(view, msg, self._listeners(ctx.voice_client), player))

    @staticmethod
    def _listeners(voice):
        """Ids of the people (not bots) in the bot's voice channel."""
        if voice is None or voice.channel is None:
            return []
        return [member.id for member in voice.channel.members if not member.bot]

    async def _fill_suggestions(self, view, msg, listeners, player):
        """The shared dropdown, scored by who is in the call and by the song
        itself: the listeners' requests and skips, songs more of them asked
        for counting for more, plus YouTube's mix for the song on now.

        Waits for the song to actually be playing first, so building the
        list never competes with the song starting. (Tested: fetching the
        mix during the stream open does not change how often googlevideo
        refuses it - 7 refusals vs 8 over the same 8 opens.)"""
        wait_started = getattr(player, 'wait_started', None)
        if wait_started is not None and not await wait_started(SUGGESTIONS_WAIT):
            log.info("'%s' not playing after %ss; building its suggestions anyway",
                     view.song[0], SUGGESTIONS_WAIT)
        if self._panel is not view:
            return                      # the song already ended or was skipped
        rows, related, blacklisted = await asyncio.gather(
            db_listener_suggestions(listeners), related_songs(view.song[1], self.bot.loop),
            db_blacklisted_links())
        view.related, view.blacklisted = related, blacklisted     # reused by "For you"
        if self._panel is not view:
            return                      # the song changed while these ran
        history = [(title, link, net * people, self._listener_note(recent, people))
                   for title, link, net, recent, people in rows]
        view.suggest.load(rank_candidates(
            history, related, self._queued_links() | {view.song[1]} | blacklisted,
            self._queued_titles() + [view.song[0]]))
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            log.warning("could not add suggestions to the panel", exc_info=True)

    async def _autoplay_pick(self, ctx):
        """Autoplay's next song, chosen the way the shared dropdown is: scored
        by the people in the call, plus YouTube's mix for the song that just
        ended - one weighted draw, so about a third of picks come from the
        mix. Songs played lately are left out. [] if there is nothing to go on."""
        listeners = self._listeners(ctx.voice_client)
        seed = self.now_playing
        view = self._panel
        if view is not None and seed and view.song[1] == seed[1] and view.related:
            # the panel fetched this song's mix while it played
            related, blacklisted = view.related, view.blacklisted
            rows = await db_listener_suggestions(listeners)
        elif seed:
            rows, related, blacklisted = await asyncio.gather(
                db_listener_suggestions(listeners), related_songs(seed[1], self.bot.loop),
                db_blacklisted_links())
        else:
            rows, blacklisted = await asyncio.gather(db_listener_suggestions(listeners), db_blacklisted_links())
            related = []
        history = [(title, link, net * people, '') for title, link, net, _recent, people in rows]
        picks = rank_candidates(
            history, related,
            {link for _title, link in self._recent} | self._queued_links() | blacklisted,
            [title for title, _link in self._recent] + self._queued_titles())
        if not picks:
            return []
        title, link, _note = picks[0]
        log.info("autoplay picked '%s' (%d listeners, %d history, %d mix)",
                 title, len(listeners), len(history), len(related))
        return [[title, link, AUTOPLAY_LABEL]]

    def _queued_titles(self):
        titles = [s[0] for s in self.queue]
        if self.now_playing:
            titles.append(self.now_playing[0])
        return titles

    def _queued_links(self):
        links = {s[1] for s in self.queue}
        if self.now_playing:
            links.add(self.now_playing[1])
        return links

    @staticmethod
    def _listener_note(recent, people):
        note = f'{int(people)} of you picked it' if people > 1 else 'one of you picked it'
        return note + (f' · {int(recent)}× this month' if recent else '')

    @staticmethod
    def _personal_note(mine):
        return f'you picked it {int(mine)}×' if mine else 'popular with the server'

    async def personal_candidates(self, user, view=None):
        """The "For you" dropdown: what `user` asks for, with YouTube's mix for
        the song on now ranked in the same way as the shared one."""
        rows = await db_suggestions(user.id)
        history = [(title, link, score, self._personal_note(mine)) for title, link, score, mine in rows]
        related = view.related if view is not None else []
        blacklisted = view.blacklisted if view is not None else set()
        return rank_candidates(history, related, self._queued_links() | blacklisted, self._queued_titles())

    # ------------------------------------------------------------------ likes

    async def ensure_liked(self, interaction, title):
        """Likes `title` for whoever clicked, unless they already have.
        Returns 'already', 'liked', or None if the database can't be reached."""
        song = self._clean(title)
        if not song:
            return None
        async with self._like_lock:
            liked = await db_has_liked(interaction.user.id, song)
            if liked is None:
                return None
            if liked:
                return 'already'
            stored = await db_log_event(*self._event_args(
                interaction.id, interaction.created_at, interaction.channel_id, 'like', title, interaction.user))
            return 'liked' if stored else None

    async def unlike(self, user, title):
        async with self._like_lock:
            return await db_unlike(user.id, self._clean(title))

    async def _offer_replacement(self, ctx, song, what_happened):
        """`song`'s link is confirmed dead (YouTube says the video is gone):
        search its title and let whoever asked for it pick the right upload."""
        results = [r for r in await search_videos(song[0], self.bot.loop) if r[1] != song[1]]
        log.info("'%s' (%s) is gone from YouTube; offering %d replacements",
                 song[0], song[1], len(results))
        if not results:
            await ctx.send(embed=qb.send_msg(
                f"{what_happened} **{song[0]}** - its video is gone from YouTube, "
                "and searching its title found nothing to replace it with"))
            return
        view = ReplaceLink(self, song, results)
        who = view.requester.mention if view.requester else 'Anyone'
        view.message = await ctx.send(embed=qb.send_msg(
            f"{what_happened} **{song[0]}** - its video is gone from YouTube.\n"
            f"{who}: pick the right upload below and it plays next, "
            "and replaces the dead link for good."), view=view)

    async def replace_link(self, song, link):
        """Swaps a dead link for `link` in the database and in the queue.
        Returns how many stored songs changed, or None if the db is down."""
        dead = song[1]
        changed = await db_replace_link(dead, link)
        log.info("replaced dead link %s with %s (%s songs)", dead, link, changed)
        if self.loop:
            # the pick takes the dead copy's place in the loop
            self.queue[:] = [s for s in self.queue if s[1] != dead]
        else:
            for queued in self.queue:
                if queued[1] == dead:
                    queued[1] = link
        return changed

    def _idle_panel(self):
        """The queue ran out: the panel stays live as a way to start again,
        without the buttons that need a song playing."""
        view, msg = self._panel, self._panel_msg
        if view is None:
            return
        view.go_idle()
        self._spawn(self._edit_panel(view, msg))

    async def _edit_panel(self, view, msg):
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            # past the 15 minutes a slash command's reply can be edited: the
            # stale buttons answer "nothing is playing" if pressed
            log.debug("could not update the panel", exc_info=True)

    async def start_autoplay(self, interaction):
        """Autoplay switched on from a panel while nothing plays: start it,
        as `.autoplay` does."""
        if self.is_playing:
            return
        self.is_playing = True          # claimed before any await
        await self.play_after(_ChannelContext.for_interaction(interaction))

    def _retire_panel(self):
        """Takes the controls off the current panel, in the background."""
        view, msg = self._panel, self._panel_msg
        self._panel = self._panel_msg = None
        if view is not None:
            self._spawn(self._strip_panel(view, msg))

    async def _strip_panel(self, view, msg):
        try:
            await msg.edit(view=None)
        except discord.HTTPException:
            # A slash command's reply can only be edited for 15 minutes; the
            # panel's interaction_check retires it on its next click instead.
            log.debug("could not strip an old panel", exc_info=True)
            return
        view.stop()

    async def queue_suggestion(self, interaction, title, link, play_next=False):
        """A pick from a suggestions dropdown: queued like `.p` (like `.pn`
        with play_next), minus the search - or, when nothing is playing,
        started straight away, joining the picker's voice channel if the bot
        is not in one."""
        song = [title, link, interaction.user]
        if self.is_playing:
            if play_next:
                self.queue.insert(0, song)
            else:
                self.queue.append(song)
            self._schedule_prefetch()
            loop_tag = " 🔁" if self.loop else ""
            who = interaction.user.mention     # a list pick has no command message to show who
            text = (f'{who} picked **{title}** to play next' if play_next
                    else f'{who} added **{title}** to queue {loop_tag}')
            embed = qb.send_msg(text)
            source = interaction.message
            if source is not None and source.flags.ephemeral:
                # A followup would show everyone a reply to a message only the
                # picker can see ("Original message was deleted").
                msg = await interaction.channel.send(embed=embed)
            else:
                msg = await interaction.followup.send(embed=embed, wait=True)
            self._record(msg, 'next' if play_next else 'queue', title, interaction.user)
            return

        voice = interaction.guild.voice_client
        connected = voice is not None and voice.is_connected()
        if not connected and interaction.user.voice is None:
            return await interaction.followup.send(
                embed=qb.send_msg('Join a voice channel first'), ephemeral=True)
        self.is_playing = True          # claimed before any await, as `.p` does
        if not connected:
            try:
                await interaction.user.voice.channel.connect()
            except Exception:
                self.is_playing = False
                log.exception("could not join voice to play a suggestion")
                return await interaction.followup.send(
                    embed=qb.send_msg("Couldn't join your voice channel"), ephemeral=True)
        await self._start_now(_ChannelContext.for_interaction(interaction), song,
                              requested_by=interaction.user)

    def _toggle_loop(self, voice):
        self.loop = not self.loop
        if self.loop and voice is not None and (voice.is_playing() or voice.is_paused()):
            self.queue.append(self.now_playing)
        if not self.loop:
            self._drop_loop_copy(self.now_playing)
        return self.loop

    def _drop_loop_copy(self, song):
        """Loop mode keeps the playing song in the queue, as the very same
        list, usually at the end (later requests can follow it). Removes that
        copy - and not a separate request for the same song."""
        for i in range(len(self.queue) - 1, -1, -1):
            if self.queue[i] is song:
                del self.queue[i]
                return

    def _leave_state(self):
        # Leaving on purpose is an immediate reset - no waiting on the
        # voice state handler to decide whether the drop was real.
        self.queue.clear()
        self.is_playing = False
        self._prefetch = None
        self._retire_panel()

    # ------------------------------------------------------------ play_events

    def _spawn(self, coro):
        task = self.bot.loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task):
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("background task failed", exc_info=task.exception())

    @staticmethod
    def _clean(title):
        return _TAGS.sub("", title or "").strip()

    def _event_args(self, event_id, when, channel_id, action, title, user):
        return (event_id, when.strftime('%Y-%m-%d %H:%M:%S'), channel_id,
                user.id if user else None,
                (user.global_name or user.name) if user else None,
                action, self._clean(title))

    def _log_event(self, event_id, when, channel_id, action, title, user):
        """Writes one play_events row in the background - never in the way of
        playback or a reply."""
        if not self._clean(title):
            return
        self._spawn(db_log_event(*self._event_args(event_id, when, channel_id, action, title, user)))

    def _record(self, message, action, title, user):
        """A play_events row for something the bot announced, keyed on the
        announcing message exactly as collect_plays keyed the history."""
        self._log_event(message.id, message.created_at, message.channel.id, action, title, user)

    # --------------------------------------------------------------- commands

    @commands.hybrid_command(aliases=["pn"])
    @app_commands.describe(query="What to search YouTube for")
    async def playnext(self, ctx, *, query: str):
        """Plays a song next (adds it to the top of the queue)"""
        async with ctx.typing():
            if not self.is_playing:
                return await ctx.send(embed=qb.send_msg(f'Nothing is playing'))

            info = await search(query)
            self.queue.insert(0, [info[0], info[1], ctx.author])
            self._schedule_prefetch()

            msg = await ctx.send(embed=qb.send_msg(f'**{info[0]}** will play next'))
            self._record(msg, 'next', info[0], ctx.author)

    @commands.hybrid_command(aliases=['s'])
    async def skip(self, ctx: Context):
        """
      Skips the current song
      """
        if not ctx.voice_client.is_playing():
            return await ctx.send(embed=qb.send_msg("Nothing is playing right now."))

        msg = await ctx.send(embed=qb.send_msg('Skipped!'))
        if self.now_playing:
            self._record(msg, 'skip', self.now_playing[0], ctx.author)
        self._skip_requested = True
        ctx.voice_client.stop()

    @commands.hybrid_command()
    async def loop(self, ctx: Context):
        """
        Toggles loop mode
      """
        on = self._toggle_loop(ctx.voice_client)
        await ctx.send(embed=qb.send_msg("Queue loop turned {status}".format(status="on 🔁" if on else "off ▶️")))

    @commands.hybrid_command(aliases=['queue','q'])
    async def list(self, ctx: Context):
        """
      Shows the current music queue as an embed in discord
      """
        async with ctx.typing():
            loop_tag = " 🔁" if self.loop else ""
            await ctx.send(embed=qb.c_playing(f'{self.now_playing[0]} {loop_tag}'))
            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.hybrid_command(aliases=['clr'])
    async def clear(self, ctx: Context):
        """
        Clears the queue
        """
        self.queue.clear()
        await ctx.send(embed=qb.send_msg('Cleared the queue!'))

    @commands.hybrid_command(aliases=['c'])
    async def current(self, ctx: Context):
        """
        Prints the song that is currently playing.
        """
        await ctx.send(embed=qb.send_msg(self.now_playing[0]))

    @commands.hybrid_command(aliases=['r', 'rm'])
    @app_commands.describe(position="Position in the queue, as shown by /list")
    async def remove(self, ctx: Context , *, position: str):
        """
        Removes song from the queue by index
        """
        try:
            song = self.queue.pop(int(position)-1)
            await ctx.send(embed=qb.removed_song(song[0]))
        except (IndexError, ValueError):
            await ctx.send(embed=qb.send_msg("Give me a position in the queue, like `.rm 3`"))

    @commands.hybrid_command(aliases=['ps'])
    @app_commands.describe(position="Position in the queue, as shown by /list")
    async def playskip(self, ctx: Context, *, position: str):
        """
        Playskips to a specific song in the queue
        """
        try:
            song = self.queue.pop(int(position)-1)
        except (IndexError, ValueError):
            return await ctx.send(embed=qb.send_msg("Give me a position in the queue, like `.ps 3`"))
        self.queue.insert(0, song)
        msg = await ctx.send(embed=qb.send_msg(f"Skipped to {int(position)}. **{song[0]}**!"))
        self._record(msg, 'skipto', song[0], ctx.author)
        self._skip_requested = True
        ctx.voice_client.stop()

    @commands.hybrid_command()
    async def shuffle(self, ctx):
        """Shuffles the current queue"""
        if not self.queue:
            return await ctx.send(embed=qb.send_msg("There is no current queue"))

        random.shuffle(self.queue)
        await ctx.send(embed=qb.send_msg("Queue shuffled!"))
        await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.hybrid_command(aliases=['stop', 'hold'])
    async def pause(self, ctx: Context):
        """
        Pauses audio playing
        """
        await ctx.send(embed=qb.send_msg('Stopped playing'))
        ctx.voice_client.pause()

    @commands.hybrid_command(aliases=['continue'])
    async def resume(self, ctx: Context):
        """
        Resumes audio playing
        """
        await ctx.send(embed=qb.send_msg('Resumed playing'))
        ctx.voice_client.resume()

    @commands.hybrid_command()
    @app_commands.describe(amount="How many random songs to queue (default 5)")
    async def prandy(self, ctx: Context, amount: int = 5):
        """
        Play random songs
        """
        async with ctx.typing():
            data = await random_songs(ctx, amount=amount)
            # Add the music
            self.queue.extend(data)
            if not self.is_playing:
                self.is_playing = True      # claimed before any await, as `.p` does
                await self.play_after(ctx)

            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.hybrid_command()
    @app_commands.describe(artist="Artist name, matched against song titles")
    async def partist(self, ctx: Context, *, artist: str):
        """
        Play song from specific artist chosen by the user
        """
        async with ctx.typing():
            data = await artist_songs(ctx, artist)
            # Add the music
            self.queue.extend(data)
            if not self.is_playing:
                self.is_playing = True      # claimed before any await, as `.p` does
                await self.play_after(ctx)

            await ctx.send(embed=qb.queue_list(self.queue), view = Paginator(self.queue, qb.queue_list) if len(self.queue)> 25 else None)

    @commands.hybrid_command(aliases=['ap'])
    async def autoplay(self, ctx: Context):
        """
        Play random songs when queue is empty forever
        """
        async with ctx.typing():
            self.auto_play = not self.auto_play
            await ctx.send(embed=qb.send_msg("Autoplay turned {status}".format(status="on 🤖" if self.auto_play else "off ▶️")))
            if not self.is_playing:
                self.is_playing = True      # claimed before any await, as `.p` does
                await self.play_after(ctx)

    @commands.hybrid_command(aliases=['B'])
    @app_commands.describe(song="A song's exact title instead of the one playing")
    async def blacklist(self, ctx: Context, *, song: Optional[str] = None):
        """Blacklists the current song or one you name - again to undo"""
        async with ctx.typing():
            if song:
                song = song.strip()
            elif self.now_playing:
                song = self.now_playing[0]
            else:
                await ctx.send(embed=qb.send_msg(f"Nothing is playing and no argument!"))
                return
            await blacklist(ctx, song)

    @commands.hybrid_command(aliases=['BL', 'gb'])
    async def getblacklist(self, ctx: Context):
        """
        display the full blacklist
        """
        async with ctx.typing():
            data = await get_blacklist(ctx)
            await ctx.send(embed=qb.queue_list(data, title="BlackList:"), view = Paginator(data, qb.queue_list) if len(data)> 25 else None)


    @commands.hybrid_command(aliases=['ly'])
    @app_commands.describe(query="A song to look up instead of the one playing")
    async def lyrics(self, ctx:Context, *, query: Optional[str] = None):
        """Shows the lyrics of the current song, or of a song you name"""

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

    @commands.hybrid_command()
    async def leave(self, ctx):
        """Stops and disconnects the bot from voice"""

        self._leave_state()
        await ctx.voice_client.disconnect()
        # Text commands have always left silently; a slash command must answer.
        if ctx.interaction is not None:
            await ctx.send(embed=qb.send_msg('👋 Left the voice channel'))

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
        await _defer(ctx)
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
        await _defer(ctx)
        if not self.queue:
            await ctx.send(embed=qb.send_msg("There is no current queue"))
            raise commands.CommandError("Queue is empty.")

