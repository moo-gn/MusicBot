"""The now playing panel: a dropdown of suggested songs plus playback buttons.

There is one live panel at a time. When the song changes the old panel's
controls are stripped; when that edit is not possible (the reply to a slash
command can only be edited for 15 minutes) the old panel's interaction_check
retires it on the first click instead. Panels do not survive a restart - a
click on one from before it gets Discord's own "interaction failed".
"""
import logging
import random

import discord

import embeds as qb

log = logging.getLogger("musicbot.panel")

SUGGESTIONS_SHOWN = 10


def pick_suggestions(rows, exclude_links, k=SUGGESTIONS_SHOWN):
    """Draws k songs without replacement, each with a chance that follows its
    score (Efraimidis-Spirakis), so the list changes every song but leans the
    way the scores do. Songs already playing or queued are left out, and a link
    stored under two titles is offered once."""
    pool, seen = [], set(exclude_links)
    for song, link, score, recent in rows:
        if not song or link in seen or score <= 0:
            continue
        seen.add(link)
        pool.append((song, link, float(score), int(recent or 0)))
    pool.sort(key=lambda r: random.random() ** (1.0 / r[2]), reverse=True)
    return pool[:k]


async def _sent_message(interaction, response):
    """The message an interaction response created."""
    resource = getattr(response, 'resource', None)
    if isinstance(resource, discord.InteractionMessage):
        return resource
    return await interaction.original_response()


class NowPlayingPanel(discord.ui.View):
    def __init__(self, cog, song):
        super().__init__(timeout=None)
        self.cog = cog
        self.song = song
        self.offered = []          # what the dropdown was filled with; never reordered
        self.taken = set()         # indexes into `offered` already queued
        self.liked = set()         # user ids, so one person can't stack likes
        self.suggest = discord.ui.Select(placeholder='Finding suggestions…', row=0, disabled=True,
                                         options=[discord.SelectOption(label='…', value='-')])
        self.suggest.callback = self.on_pick
        self.add_item(self.suggest)
        self._paint()

    # ------------------------------------------------------------- display
    def _paint(self, voice=None):
        paused = voice is not None and voice.is_paused()
        self.pause_button.label = 'Resume' if paused else 'Pause'
        self.pause_button.emoji = '▶️' if paused else '⏸️'
        self.loop_button.style = discord.ButtonStyle.success if self.cog.loop else discord.ButtonStyle.secondary
        self.autoplay_button.style = discord.ButtonStyle.success if self.cog.auto_play else discord.ButtonStyle.secondary

    def set_suggestions(self, picks):
        self.offered = list(picks)
        self._fill_select('No suggestions right now')

    def _fill_select(self, empty_text):
        left = [(i, p) for i, p in enumerate(self.offered) if i not in self.taken]
        if left:
            self.suggest.options = [
                discord.SelectOption(label=title[:100], value=str(i),
                                     description=f'{recent}× in the last month' if recent else None)
                for i, (title, _link, _score, recent) in left]
            self.suggest.placeholder = 'Suggested songs'
            self.suggest.disabled = False
        else:
            self.suggest.options = [discord.SelectOption(label='…', value='-')]
            self.suggest.placeholder = empty_text
            self.suggest.disabled = True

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
        log.error("panel control %r failed", getattr(item, 'label', item), exc_info=error)
        notice = qb.send_msg("That didn't work - the matching command still will")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=notice, ephemeral=True)
            else:
                await interaction.response.send_message(embed=notice, ephemeral=True)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------- dropdown
    async def on_pick(self, interaction):
        index = int(self.suggest.values[0])
        if index in self.taken:
            # two people picked from the same list at once
            return await interaction.response.send_message(
                embed=qb.send_msg('That one is already queued'), ephemeral=True)
        self.taken.add(index)
        title, link = self.offered[index][0], self.offered[index][1]
        self._fill_select('All suggestions are queued')
        await interaction.response.edit_message(view=self)
        await self.cog.queue_suggestion(interaction, title, link)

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
        if interaction.user.id in self.liked:
            return await interaction.response.send_message(
                embed=qb.send_msg('Already liked ❤️'), ephemeral=True)
        self.liked.add(interaction.user.id)
        # The reply is only visible to the liker, so the row is keyed on the
        # interaction itself rather than on a message.
        self.cog._log_event(interaction.id, interaction.created_at, interaction.channel_id,
                            'like', self.song[0], interaction.user)
        await interaction.response.send_message(
            embed=qb.send_msg(f'❤️ Liked **{self.song[0]}** - it will come up more in suggestions'),
            ephemeral=True)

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
