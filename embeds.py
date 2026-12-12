import sys
from discord import Embed
from typing import List

sys.path.append("..")
import credentials

color_in = 0x8dffd3
# {user id: label} shown after that person's name as "Requested by" - kept in
# credentials.py, out of the repo.
REQUESTER_LABELS = getattr(credentials, 'requester_labels', {})

def queue_list(song_list: List[str], page: int = 1, title = "Song Queue:"):
  """
  Generates an embed that displays the current music queue
  :params: song_list - List[str]
  """
  embed = Embed(title=title, color=color_in)
  embed.set_thumbnail(url='https://cdn.discordapp.com/attachments/901624454688440430/901664414963499079/musicStops.png')
    
  total_pages = -(-len(song_list) // 25)  # ceil division
  embed.set_footer(text=f'{page}/{total_pages}')
    
  start = (page - 1) * 25
  end = min(start + 25, len(song_list))  # limit to 25 entries
    
  for i in range(start, end):
      embed.add_field(name=f'{i + 1}. {song_list[i][0]}', value='\u200b', inline=False)

  return embed

def lyric_embed(chunks: List[str],page: int = 1, title: str = "Lyrics"):
  """
  Generates an embed that displays the lyrics of passed song
  :params: lyric chunks 4000 char max - List[str]
  """
  embed = Embed(title=title, description=chunks[page - 1], color=color_in)
  embed.set_thumbnail(url='https://cdn.discordapp.com/attachments/901624454688440430/901664414963499079/musicStops.png')
    
  total_pages = len(chunks)
  embed.set_footer(text=f'{page}/{total_pages}')

  return embed

def help_list(command_list: List[str]):
  """
  Generates an embed that displays the current supported commands
  :params: command_list - List[str]
  """
  embed = Embed(title = 'Commands:', color=color_in)
  embed.set_thumbnail(url = 'https://cdn.discordapp.com/attachments/901624454688440430/901664414963499079/musicStops.png')
  for i in range(len(command_list)):
    embed.add_field(name=command_list[i].split(':')[0], value = command_list[i].split(':')[1], inline=False)
  return embed   

def c_playing(song_name: str):
  """
  Generates an embed that displays the song that is currently playing
  :params: song_name - str
  """
  embed = Embed(color=color_in)
  embed.add_field(name = 'Currently Playing:', value = song_name, inline=False)
  return embed  

def play_next(song_name: str):
  """
  Generates an embed in the form "Playing {song_name} next"
  :params: song_name - str
  """
  return Embed(description =f'Playing {song_name} next', color=color_in)

def song_playing(song_name: str):
  """
  Generates an embed in the form "Playing {song_name}"
  :params: song_name - str
  """
  return Embed(description =f'Playing {song_name}', color=color_in)

def add_song_playing(song_name: str):
  """
  Generates an embed in the form "Added {song_name} to the queue"
  :params: song_name - str
  """
  return Embed(description = f'Added {song_name} to the queue', color=color_in)

def removed_song(song_name: str):
  """
  Generates an embed in the form "Removed {song_name} from the queue"
  :params: song_name - str
  """
  return Embed(description = f'Removed {song_name} from the queue', color=color_in)

def send_msg(message: str):
  """
  Generates an embed that displays the message
  :params: message - str
  """
  return Embed(description = message, color=color_in)  

def _clock(seconds):
  """42:07 / 1:02:07, or None for a live stream with no length."""
  if not seconds:
    return None
  seconds = int(seconds)
  hours, rest = divmod(seconds, 3600)
  minutes, secs = divmod(rest, 60)
  return f'{hours}:{minutes:02}:{secs:02}' if hours else f'{minutes}:{secs:02}'

def now_playing(title: str, link: str, duration, requester=None, thumbnail=None, tags: str = ''):
  """
  The now playing panel. The title is the embed's own link, which keeps
  brackets in song names from breaking markdown. Mentions inside an embed
  never ping, so naming the requester is safe.
  """
  embed = Embed(title=(title or link)[:256], url=link, color=color_in)
  embed.set_author(name='Now Playing')
  embed.add_field(name='Duration', value=f'`{_clock(duration) or "live"}`', inline=True)
  # a person, a label such as autoplay's, or nobody (a random pick)
  who = requester.mention if hasattr(requester, 'mention') else (requester or '🎲 random pick')
  label = REQUESTER_LABELS.get(getattr(requester, 'id', None))
  if label:
    who = f'{who} ({label})'
  embed.add_field(name='Requested by', value=who, inline=True)
  if thumbnail:
    embed.set_thumbnail(url=thumbnail)
  if tags:
    embed.set_footer(text=tags)
  return embed
