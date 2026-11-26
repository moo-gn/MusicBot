"""The now playing panel: a dropdown of suggested songs plus playback buttons.

There is one live panel at a time. When the queue runs out the panel stays,
minus the playback buttons, as a quick way to start again: a pick from its
list or turning Autoplay on starts playing. When the song changes the old
panel's controls are stripped; when that edit is not possible (the reply to a slash
command can only be edited for 15 minutes) the old panel's interaction_check
retires it on the first click instead. Panels do not survive a restart - a
click on one from before it gets Discord's own "interaction failed".

A panel is one message that everybody sees the same way, so anything personal
- "For you" suggestions, whether you liked a song - is answered privately
with a message only the clicker can see.
"""
import logging
import random
import re

import discord

import embeds as qb

log = logging.getLogger("musicbot.panel")

SUGGESTIONS_SHOWN = 10
REPLACE_TIMEOUT = 30 * 60    # how long a dead song's replacement list stays open
YOUTUBE_NOTE = '▶ YouTube mix for this song'
# Two signals make up a list: the people (their history, as scored rows) and
# the song itself (YouTube's mix for what is playing). A song with both - the
# room plays it and YouTube relates it to this one - counts RELATED_BOOST
# times. A mix song nobody has played weighs MIX_WEIGHT average history songs.
RELATED_BOOST = 3
MIX_WEIGHT = 2.0


_UPLOAD_NOISE = re.compile(
    r"\(.*?\)|\[.*?\]|\b(official|music|video|audio|lyrics?|visuali[sz]er|hq|hd|4k|remaster(ed)?|ft|feat)\b", re.I)


def song_key(title):
    """A rough identity for a song across uploads, so 'Halsey - Without Me
    (Official Video)' and 'Halsey - Without Me [Audio]' count as one. YouTube's
    mix mostly links other uploads than the ones the server played, so links
    alone almost never match. Titles too short to tell apart get no key."""
    key = " ".join(re.sub(r"[^\w]+", " ", _UPLOAD_NOISE.sub(" ", (title or "").lower())).split())
    return key if len(key) >= 8 else None


def rank_candidates(history, related, exclude_links, exclude_titles=()):
    """Merges history rows (title, link, score, note) and YouTube's mix
    (title, link) into one list of (title, link, note), drawn without
    replacement with chances that follow the scores (Efraimidis-Spirakis):
    the order changes every time but leans the way the scores do. Songs
    playing or queued are left out by link and by title, and a song
    offered under two uploads appears once. One upload stored under two
    titles (a replaced dead link, a renamed copy) is one song: its titles'
    scores add up."""
    seen = set(exclude_links)
    seen_keys = {k for k in map(song_key, exclude_titles) if k}
    mix_links = {link for _title, link in related}
    mix_keys = {k for k in (song_key(title) for title, _link in related) if k}
    rows = []
    by_link = {}
    for title, link, score, note in history:
        if not title or score <= 0:
            continue
        if link in by_link:
            by_link[link][2] += float(score)
            continue
        key = song_key(title)
        if link in seen or (key and key in seen_keys):
            continue
        seen.add(link)
        if key:
            seen_keys.add(key)
        row = [title, link, float(score), note, key]
        rows.append(row)
        by_link[link] = row
    average = sum(r[2] for r in rows) / len(rows) if rows else 1.0
    for row in rows:
        if row[1] in mix_links or (row[4] and row[4] in mix_keys):
            row[2] *= RELATED_BOOST
            row[3] = f'▶ {row[3]} · in the mix'
    for title, link in related:
        key = song_key(title)
        if not title or link in seen or (key and key in seen_keys):
            continue
        seen.add(link)
        if key:
            seen_keys.add(key)
        rows.append([title, link, MIX_WEIGHT * average, YOUTUBE_NOTE, key])
    rows.sort(key=lambda r: random.random() ** (1.0 / r[2]), reverse=True)
    return [(title, link, note) for title, link, _score, note, _key in rows]


def like_embed(title, liked, *, already=False, ok=True):
    if not ok:
        return qb.send_msg("Couldn't reach the database - try again in a moment")
    if liked and already:
        return qb.send_msg(f'You already liked **{title}** ❤️')
    if liked:
        return qb.send_msg(f'❤️ Liked **{title}** - it will come up more in your suggestions')
    return qb.send_msg(f'💔 Removed your like from **{title}**')


async def _sent_message(interaction, response):
    """The message an interaction response created."""
    resource = getattr(response, 'resource', None)
    if isinstance(resource, discord.InteractionMessage):
        return resource
    return await interaction.original_response()


async def _report_error(interaction, error, item):
    log.error("panel control %r failed", getattr(item, 'label', item) or item, exc_info=error)
    notice = qb.send_msg("That didn't work - the matching command still will")
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=notice, ephemeral=True)
        else:
            await interaction.response.send_message(embed=notice, ephemeral=True)
    except discord.HTTPException:
        pass


def in_the_call(interaction):
    """Whether the clicker is in the bot's voice channel - or, when the bot is
    in none, in any voice channel (a pick then joins theirs). Keeps people who
    are not listening from driving the music."""
    voice = interaction.guild.voice_client if interaction.guild else None
    where = getattr(getattr(interaction.user, 'voice', None), 'channel', None)
    if voice is None or not voice.is_connected() or voice.channel is None:
        return where is not None
    return where is not None and where.id == voice.channel.id


async def _not_in_the_call(interaction):
    voice = interaction.guild.voice_client if interaction.guild else None
    channel = getattr(voice, 'channel', None)
    text = (f'Only people in **{channel.name}** can use this - join it first'
            if channel is not None else 'Join a voice channel first')
    await interaction.response.send_message(embed=qb.send_msg(text), ephemeral=True)
    return False


class SuggestionSelect(discord.ui.Select):
    """A dropdown over (title, link, note) candidates. Ten are shown at a time;
    each pick is queued and the next candidate slides in, so it keeps offering
    songs for as long as people keep picking."""

    def __init__(self, cog, ready_text, row=0):
        super().__init__(placeholder='Finding suggestions…', row=row, disabled=True,
                         options=[discord.SelectOption(label='…', value='-')])
        self.cog = cog
        self.ready_text = ready_text
        self.candidates = []       # never reordered: an option's value is its index here
        self.shown = []            # indexes currently in the dropdown
        self.next = 0              # first candidate not yet brought in

    def load(self, candidates):
        self.candidates = list(candidates)
        self.shown = list(range(min(SUGGESTIONS_SHOWN, len(self.candidates))))
        self.next = len(self.shown)
        self._render('No suggestions right now')

    def _render(self, empty_text):
        if self.shown:
            self.options = [
                discord.SelectOption(label=self.candidates[i][0][:100], value=str(i),
                                     description=(self.candidates[i][2] or '')[:100] or None)
                for i in self.shown]
            self.placeholder = self.ready_text
            self.disabled = False
        else:
            self.options = [discord.SelectOption(label='…', value='-')]
            self.placeholder = empty_text
            self.disabled = True

    async def callback(self, interaction):
        index = int(self.values[0])
        if index not in self.shown:
            # two people picked the same song from the same list at once
            return await interaction.response.send_message(
                embed=qb.send_msg('That one is already queued'), ephemeral=True)
        self.shown.remove(index)
        title, link, _note = self.candidates[index]
        busy = self.cog._queued_links() | {link}
        while self.next < len(self.candidates):
            candidate = self.next
            self.next += 1
            if self.candidates[candidate][1] not in busy:
                self.shown.append(candidate)
                break
        self._render('All suggestions are queued')
        await interaction.response.edit_message(view=self.view)
        await self.cog.queue_suggestion(interaction, title, link)


class PersonalSuggestions(discord.ui.View):
    """The private dropdown behind the panel's "For you" button."""

    def __init__(self, cog, candidates):
        super().__init__(timeout=600)
        self.suggest = SuggestionSelect(cog, 'Suggested for you')
        self.add_item(self.suggest)
        self.suggest.load(candidates)

    async def interaction_check(self, interaction):
        return in_the_call(interaction) or await _not_in_the_call(interaction)

    async def on_error(self, interaction, error, item):
        await _report_error(interaction, error, item)


class LikeView(discord.ui.View):
    """A private Like / Unlike toggle for one song."""

    def __init__(self, cog, title, liked):
        super().__init__(timeout=600)
        self.cog = cog
        self.title = title
        self._show(liked)

    def _show(self, liked):
        self.liked = liked
        self.toggle.label = 'Unlike' if liked else 'Like'
        self.toggle.emoji = '💔' if liked else '❤️'

    @discord.ui.button(label='Unlike', style=discord.ButtonStyle.secondary)
    async def toggle(self, interaction, button):
        await interaction.response.defer()
        if self.liked:
            ok = await self.cog.unlike(interaction.user, self.title)
        else:
            ok = await self.cog.ensure_liked(interaction, self.title) is not None
        if ok:
            self._show(not self.liked)
        await interaction.edit_original_response(embed=like_embed(self.title, self.liked, ok=ok), view=self)

    async def on_error(self, interaction, error, item):
        await _report_error(interaction, error, item)


class ReplaceLink(discord.ui.View):
    """Offered when a song's link is confirmed dead: YouTube's results for its
    title. Whoever asked for the song picks (anyone, when nobody did - an
    autoplay or random pick); the pick plays next and becomes the song's link
    in the database, so it never breaks again."""

    def __init__(self, cog, song, results):
        super().__init__(timeout=REPLACE_TIMEOUT)
        self.cog, self.song, self.results = cog, song, results
        requester = song[2] if len(song) > 2 else None
        self.requester = requester if hasattr(requester, 'id') else None
        self.message = None
        self.choice = discord.ui.Select(placeholder='Pick the right upload', options=[
            discord.SelectOption(
                label=title[:100], value=str(i),
                description=' · '.join(p for p in (channel, qb._clock(duration)) if p)[:100] or None)
            for i, (title, _link, channel, duration) in enumerate(results)])
        self.choice.callback = self.picked
        self.add_item(self.choice)

    async def interaction_check(self, interaction):
        if not in_the_call(interaction):
            return await _not_in_the_call(interaction)
        if self.requester is None or interaction.user.id == self.requester.id:
            return True
        await interaction.response.send_message(embed=qb.send_msg(
            f'Only {self.requester.mention} can pick this one - they asked for it'), ephemeral=True)
        return False

    async def picked(self, interaction):
        title, link, _channel, _duration = self.results[int(self.choice.values[0])]
        self.stop()
        await interaction.response.edit_message(embed=qb.send_msg(
            f"🔗 {interaction.user.mention} replaced **{self.song[0]}**'s dead link with **{title}**"), view=None)
        if await self.cog.replace_link(self.song, link) is None:
            await interaction.followup.send(embed=qb.send_msg(
                "Couldn't save the new link to the database - playing it anyway"), ephemeral=True)
        await self.cog.queue_suggestion(interaction, self.song[0], link, play_next=True)

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction, error, item):
        await _report_error(interaction, error, item)


class NowPlayingPanel(discord.ui.View):
    def __init__(self, cog, song):
        super().__init__(timeout=None)
        self.cog = cog
        self.song = song
        self.related = []          # YouTube's mix for this song, once fetched
        self.blacklisted = set()   # and the blacklist it was filtered with
        self.suggest = SuggestionSelect(cog, 'Suggested songs')
        self.add_item(self.suggest)
        self._paint()

    # ------------------------------------------------------------- display
    def go_idle(self):
        """The queue ran out: keep the list, Like, For you, Autoplay and
        Leave; drop the buttons that need a song playing."""
        for item in (self.pause_button, self.skip_button, self.loop_button, self.shuffle_button):
            self.remove_item(item)

    def _paint(self, voice=None):
        paused = voice is not None and voice.is_paused()
        self.pause_button.label = 'Resume' if paused else 'Pause'
        self.pause_button.emoji = '▶️' if paused else '⏸️'
        self.loop_button.style = discord.ButtonStyle.success if self.cog.loop else discord.ButtonStyle.secondary
        self.autoplay_button.style = discord.ButtonStyle.success if self.cog.auto_play else discord.ButtonStyle.secondary

    # ------------------------------------------------------------- guards
    async def interaction_check(self, interaction):
        voice = interaction.guild.voice_client if interaction.guild else None
        if self.cog._panel is self and voice is not None and voice.is_connected():
            return in_the_call(interaction) or await _not_in_the_call(interaction)
        # An old song's panel, or the bot has left: take the controls away.
        if self.cog._panel is self:
            self.cog._panel = self.cog._panel_msg = None
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(embed=qb.send_msg(
            "That panel's song is over - use the newest panel or `/play`"), ephemeral=True)
        self.stop()
        return False

    async def on_error(self, interaction, error, item):
        await _report_error(interaction, error, item)

    # ------------------------------------------------------------- row 1
    @discord.ui.button(label='Pause', emoji='⏸️', style=discord.ButtonStyle.secondary, row=1)
    async def pause_button(self, interaction, button):
        voice = interaction.guild.voice_client
        if voice.is_paused():
            voice.resume()
        elif voice.is_playing():
            voice.pause()
        self._paint(voice)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label='Skip', emoji='⏭️', style=discord.ButtonStyle.primary, row=1)
    async def skip_button(self, interaction, button):
        voice = interaction.guild.voice_client
        if not (voice.is_playing() or voice.is_paused()):
            return await interaction.response.send_message(
                embed=qb.send_msg('Nothing is playing right now.'), ephemeral=True)
        title = self.song[0]
        response = await interaction.response.send_message(
            embed=qb.send_msg(f'⏭️ {interaction.user.mention} skipped **{title}**'))
        self.cog._skip_requested = True
        voice.stop()
        self.cog._record(await _sent_message(interaction, response), 'skip', title, interaction.user)

    @discord.ui.button(label='Like', emoji='❤️', style=discord.ButtonStyle.secondary, row=1)
    async def like_button(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        title = self.song[0]
        result = await self.cog.ensure_liked(interaction, title)
        if result is None:
            return await interaction.followup.send(embed=like_embed(title, False, ok=False), ephemeral=True)
        await interaction.followup.send(embed=like_embed(title, True, already=result == 'already'),
                                        view=LikeView(self.cog, title, True), ephemeral=True)

    # ------------------------------------------------------------- row 2
    @discord.ui.button(label='Loop', emoji='🔁', style=discord.ButtonStyle.secondary, row=2)
    async def loop_button(self, interaction, button):
        voice = interaction.guild.voice_client
        on = self.cog._toggle_loop(voice)
        self._paint(voice)
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(embed=qb.send_msg(
            f"Queue loop turned {'on 🔁' if on else 'off ▶️'} by {interaction.user.mention}"))

    @discord.ui.button(label='Shuffle', emoji='🔀', style=discord.ButtonStyle.secondary, row=2)
    async def shuffle_button(self, interaction, button):
        if not self.cog.queue:
            return await interaction.response.send_message(
                embed=qb.send_msg('There is no current queue'), ephemeral=True)
        random.shuffle(self.cog.queue)
        self.cog._schedule_prefetch()
        await interaction.response.send_message(
            embed=qb.send_msg(f'🔀 {interaction.user.mention} shuffled the queue'))

    @discord.ui.button(label='For you', emoji='✨', style=discord.ButtonStyle.secondary, row=2)
    async def for_you_button(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        candidates = await self.cog.personal_candidates(interaction.user, self)
        if not candidates:
            return await interaction.followup.send(
                embed=qb.send_msg('Nothing to suggest for you right now'), ephemeral=True)
        await interaction.followup.send(
            embed=qb.send_msg(f'Picked for {interaction.user.mention} from what you play'),
            view=PersonalSuggestions(self.cog, candidates), ephemeral=True)

    # ------------------------------------------------------------- row 3
    @discord.ui.button(label='Autoplay', emoji='🤖', style=discord.ButtonStyle.secondary, row=3)
    async def autoplay_button(self, interaction, button):
        self.cog.auto_play = not self.cog.auto_play
        self._paint(interaction.guild.voice_client)
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(embed=qb.send_msg(
            f"Autoplay turned {'on 🤖' if self.cog.auto_play else 'off ▶️'} by {interaction.user.mention}"))
        if self.cog.auto_play:
            await self.cog.start_autoplay(interaction)      # nothing playing: start now

    @discord.ui.button(label='Leave', emoji='⏹️', style=discord.ButtonStyle.danger, row=3)
    async def leave_button(self, interaction, button):
        voice = interaction.guild.voice_client
        self.cog._leave_state()
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(embed=qb.send_msg(f'👋 {interaction.user.mention} ended the session'))
        await voice.disconnect()
        self.stop()
