"""The now playing panel: a dropdown of suggested songs plus playback buttons.

There is one live panel at a time. When the song changes the old panel's
controls are stripped; when that edit is not possible (the reply to a slash
command can only be edited for 15 minutes) the old panel's interaction_check
retires it on the first click instead. Panels do not survive a restart - a
click on one from before it gets Discord's own "interaction failed".

A panel is one message that everybody sees the same way, so anything personal
- "For you" suggestions, whether you liked a song - is answered privately
with a message only the clicker can see.
"""
import logging
import random

import discord

import embeds as qb

log = logging.getLogger("musicbot.panel")

SUGGESTIONS_SHOWN = 10
YOUTUBE_EVERY = 3          # every third suggestion comes from YouTube's mix
YOUTUBE_NOTE = '▶ YouTube mix for this song'


def pick_suggestions(rows, exclude_links, k=SUGGESTIONS_SHOWN):
    """Draws k of the (title, link, score, note) rows without replacement,
    each with a chance that follows its score (Efraimidis-Spirakis), so the
    list changes every song but leans the way the scores do. Songs already
    playing or queued are left out, and a link stored under two titles is
    offered once. Returns (title, link, note)."""
    pool, seen = [], set(exclude_links)
    for title, link, score, note in rows:
        if not title or link in seen or score <= 0:
            continue
        seen.add(link)
        pool.append((title, link, float(score), note))
    pool.sort(key=lambda r: random.random() ** (1.0 / r[2]), reverse=True)
    return [(title, link, note) for title, link, _score, note in pool[:k]]


def youtube_candidates(related, exclude_links):
    """YouTube's mix as (title, link, note), minus anything excluded."""
    out, seen = [], set(exclude_links)
    for title, link in related:
        if link not in seen:
            seen.add(link)
            out.append((title, link, YOUTUBE_NOTE))
    return out


def blend(history, youtube):
    """Two from the server's history, then one from YouTube's mix, repeated.
    Whichever runs out first, the other fills the rest."""
    out, history, youtube = [], list(history), list(youtube)
    while history or youtube:
        out.extend(history[:YOUTUBE_EVERY - 1])
        del history[:YOUTUBE_EVERY - 1]
        if youtube:
            out.append(youtube.pop(0))
    return out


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
            return True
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

    @discord.ui.button(label='Leave', emoji='⏹️', style=discord.ButtonStyle.danger, row=3)
    async def leave_button(self, interaction, button):
        voice = interaction.guild.voice_client
        self.cog._leave_state()
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(embed=qb.send_msg(f'👋 {interaction.user.mention} ended the session'))
        await voice.disconnect()
        self.stop()
