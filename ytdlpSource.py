import asyncio
import logging
import re
import threading

from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp as youtube_dl

log = logging.getLogger("musicbot.ytdlp")


class _YTDLPLogger:
    """Routes yt-dlp's own output into the logging module so it lands in the
    log file with timestamps instead of scrolling past on stdout."""

    def debug(self, msg):
        if msg.startswith('[debug] ') or 'cookies from firefox' in msg.lower():
            log.debug(msg)
        else:
            log.info(msg)

    def info(self, msg):
        log.info(msg)

    def warning(self, msg):
        log.warning(msg)

    def error(self, msg):
        log.error(msg)


ytdl_format_options = {
    # YouTube no longer offers audio-only formats for most videos, so the tail
    # of this list matters: without it the selector falls through to `best`,
    # which is the 1080p rendition (800 kbps) played for its audio alone.
    # 93 is 360p with the same AAC-LC 128k audio at 216 kbps.
    "format": "251/250/249/bestaudio[ext=webm]/bestaudio/93/94/best[height<=480]/best",
    'outtmpl': '%(extractor)s-%(id)s-%(title)s.%(ext)s',
    'restrictfilenames': True,
    'noplaylist': True,
    'nocheckcertificate': True,
    'ignoreerrors': False,
    'logtostderr': False,
    'quiet': False,
    'verbose': True,          # [debug] lines only reach the file handler
    'no_warnings': False,     # warnings are exactly what we want to see
    'logger': _YTDLPLogger(),
    'extract_flat': False,
    'skip_download': True,
    'cachedir': False,
    'default_search': 'auto',
    'source_address': '0.0.0.0',  # bind to ipv4 since ipv6 addresses cause issues sometimes
    'socket_timeout': 15,     # never let a stalled request hang the bot
    'retries': 2,
}

ffmpeg_options = {
	# -rw_timeout (microseconds) is the only bound on a stream that accepts the
	# connection and then sends nothing. Without it ffmpeg waits forever, the
	# player thread blocks in read(), is_playing() stays True and the after
	# callback never fires - the bot looks alive but nothing plays and skip
	# does nothing. 15s is far longer than any healthy read takes.
	# -reconnect_on_http_error 403: googlevideo refuses a share of stream opens at
	# random (the same url answers 403, then 206 seconds later), and each refusal
	# used to end the song after a second. ffmpeg now retries that url, bounded by
	# -reconnect_delay_max: a url that is really dead still gives up in ~6s.
	'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -reconnect_on_http_error 403 -rw_timeout 15000000','options': '-vn -af dynaudnorm=f=150:g=15'
}

# Signed out is the fast path: audio-only opus at ~133 kbps in about 2s. The
# cookie jar is only worth paying for when YouTube refuses, which in practice
# means age restricted videos.
COOKIE_BROWSER = "firefox"

# A YoutubeDL is not safe to use from two threads at once, and the prefetch
# runs while other fetches do. Building one costs ~95ms, so each executor
# thread keeps its own pair instead of building one per song.
_per_thread = threading.local()


def _downloader(cookies):
    name = 'with_cookies' if cookies else 'signed_out'
    downloader = getattr(_per_thread, name, None)
    if downloader is None:
        options = ytdl_format_options
        if cookies:
            options = {**options, 'cookiesfrombrowser': (COOKIE_BROWSER,)}
        downloader = youtube_dl.YoutubeDL(options)
        setattr(_per_thread, name, downloader)
    return downloader

EXTRACT_TIMEOUT = 45


class YTDLPSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=1):
        super().__init__(source, volume)

        self.data = data

        self.title = data.get('title')
        self.url = data.get('webpage_url')
        # Set once ffmpeg hands over real audio, i.e. the stream opened. Built
        # on the event loop (from_data runs there); read() runs on the audio
        # thread, so it signals through call_soon_threadsafe.
        self._loop = asyncio.get_running_loop()
        self._started = asyncio.Event()
        self._signalled = False

    def read(self):
        data = super().read()
        if data and not self._signalled:
            self._signalled = True
            self._loop.call_soon_threadsafe(self._started.set)
        return data

    @property
    def started(self):
        """Whether any audio has come out of the stream yet."""
        return self._signalled

    async def wait_started(self, timeout):
        """True once audio is flowing, False if it has not after `timeout`s."""
        try:
            await asyncio.wait_for(self._started.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    @classmethod
    async def fetch_data(cls, url, *, loop=None, timeout=EXTRACT_TIMEOUT):
        """The yt-dlp half on its own - the slow part, and the only part that is
        safe to run ahead of time. Starts no processes."""
        loop = loop or asyncio.get_event_loop()
        try:
            data = await cls._extract(False, url, loop, timeout)
        except youtube_dl.utils.DownloadError as e:
            # Age restricted and members-only videos need an account; anything
            # else that failed signed out is worth one retry with cookies too.
            log.warning("signed out extraction failed for %s (%s); "
                        "retrying with %s cookies", url, e, COOKIE_BROWSER)
            data = await cls._extract(True, url, loop, timeout)
        if 'entries' in data:
            # A url that is not a video - the homepage, a channel, a dead search -
            # comes back as a playlist with nothing in it. Raising here routes it
            # through the same handling as an unavailable video instead of an
            # IndexError no caller expects.
            entries = data['entries'] or []
            if not entries:
                raise youtube_dl.utils.DownloadError(
                    f"nothing playable found at {url}")
            data = entries[0]

        log.debug("selected format %s (%s, vcodec=%s) for %s",
                  data.get('format_id'), data.get('protocol'), data.get('vcodec'),
                  data.get('title'))
        return data

    @classmethod
    def from_data(cls, data):
        """ffmpeg is spawned here, so only call this when playback starts."""
        source = discord.FFmpegPCMAudio(data['url'], **ffmpeg_options)
        return cls(source, data=data)

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=True, timeout=EXTRACT_TIMEOUT):
        return cls.from_data(await cls.fetch_data(url, loop=loop, timeout=timeout))

    @staticmethod
    async def _extract(cookies, url, loop, timeout):
        def extract():
            downloader = _downloader(cookies)
            # yt-dlp caches the cookiejar on the YoutubeDL object for its whole
            # lifetime, so a long running bot would keep using whatever the
            # browser held at startup and never notice a rotation. Dropping the
            # cached property re-reads the browser; it costs about 40ms.
            downloader.__dict__.pop('cookiejar', None)
            return downloader.extract_info(url, download=False)

        return await asyncio.wait_for(
            loop.run_in_executor(None, extract), timeout=timeout)


# YouTube's "Mix" for a video is its autoplay radio. Fetched signed out it is
# related to the song, not to anyone's account (with cookies the top ten had
# 0-1 songs in common with it). Capped to its first page it takes ~1.5s;
# uncapped, yt-dlp walks all ~2000 entries and takes half a minute.
MIX_LIMIT = 25
mix_options = {
    'extract_flat': 'in_playlist',
    'playlistend': MIX_LIMIT,
    'skip_download': True,
    'quiet': True,
    'no_warnings': True,
    'logger': _YTDLPLogger(),
    'cachedir': False,
    'source_address': '0.0.0.0',
    'socket_timeout': 15,
}


# YouTube's own words for a video that is gone for good. Refusals that pass -
# rate limits ("try again later"), sign-in and bot checks, network errors -
# never count, or a working link would be offered for replacement.
_GONE = re.compile(r"video unavailable|private video|has been removed|no longer available"
                   r"|account associated with this video has been terminated"
                   r"|not made this video available in your country", re.I)
_PASSING = re.compile(r"try again later|rate.limit|sign in|captcha|not a bot|http error"
                      r"|timed out|blocked", re.I)


def is_gone(error):
    """True when an error from fetch_data says the video itself is gone, as
    opposed to YouTube refusing us for now."""
    if not isinstance(error, youtube_dl.utils.DownloadError):
        return False
    message = str(error)
    if re.search(r"\bPrivate video\b", message):
        return True     # its message says "sign in if you've been granted access"
    return bool(_GONE.search(message)) and not _PASSING.search(message)


SEARCH_RESULTS = 5


async def search_videos(query, loop, limit=SEARCH_RESULTS, timeout=EXTRACT_TIMEOUT):
    """[(title, link, channel, duration)] for a YouTube search, or [] - never
    raises. Signed out first; with cookies when that finds nothing, because
    YouTube hides results for explicit words from signed-out searches."""
    signed_out = {**mix_options, 'playlistend': limit}

    def extract(options):
        with youtube_dl.YoutubeDL(options) as ydl:
            return ydl.extract_info(f"ytsearch{limit}:{query}", download=False)

    for options in (signed_out, {**signed_out, 'cookiesfrombrowser': (COOKIE_BROWSER,)}):
        try:
            info = await asyncio.wait_for(loop.run_in_executor(None, extract, options), timeout=timeout)
        except Exception:
            log.warning("youtube search failed for %r", query, exc_info=True)
            continue
        results = [(entry['title'], f"https://www.youtube.com/watch?v={entry['id']}",
                    entry.get('channel') or entry.get('uploader') or '', entry.get('duration'))
                   for entry in (info or {}).get('entries') or []
                   if entry and entry.get('id') and entry.get('title')]
        if results:
            return results
    return []


# A pasted playlist is queued up to this many songs.
PLAYLIST_LIMIT = 100


def playlist_id(text):
    """The id of the YouTube playlist a pasted link points at, or None. A Mix
    (RD...) is YouTube's radio for one video, not a list anyone made: a link
    out of one plays just its video, as before."""
    url = urlparse((text or '').strip())
    host = url.netloc.lower()
    if not (host in ('youtube.com', 'youtu.be') or host.endswith('.youtube.com')):
        return None
    list_id = parse_qs(url.query).get('list', [None])[0]
    if not list_id or list_id.startswith('RD'):
        return None
    return list_id


async def playlist_songs(list_id, loop, limit=PLAYLIST_LIMIT, timeout=EXTRACT_TIMEOUT):
    """(name, [(title, link)], total) for a YouTube playlist: its first `limit`
    playable videos and how many it holds. Raises if it can't be read."""
    options = {**mix_options, 'playlistend': limit}

    def extract():
        with youtube_dl.YoutubeDL(options) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/playlist?list={list_id}", download=False)

    info = await asyncio.wait_for(loop.run_in_executor(None, extract), timeout=timeout)
    songs = []
    for entry in (info or {}).get('entries') or []:
        if not entry:
            continue
        title = entry.get('title')
        # deleted and private videos stay listed as "[Deleted video]" etc.
        if entry.get('id') and title and not re.fullmatch(r"\[(Deleted|Private) video\]", title):
            songs.append((title, f"https://www.youtube.com/watch?v={entry['id']}"))
    return (info or {}).get('title') or 'the playlist', songs, (info or {}).get('playlist_count')


async def related_songs(link, loop, timeout=EXTRACT_TIMEOUT):
    """[(title, link)] from YouTube's mix for the video at `link`, or [] if
    there is none or it can't be fetched. Never raises."""
    video_id = parse_qs(urlparse(link or '').query).get('v', [None])[0]
    if not video_id:
        return []

    def extract():
        with youtube_dl.YoutubeDL(mix_options) as ydl:
            return ydl.extract_info(
                f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}", download=False)

    try:
        info = await asyncio.wait_for(loop.run_in_executor(None, extract), timeout=timeout)
    except Exception:
        log.warning("youtube mix unavailable for %s", link, exc_info=True)
        return []
    songs = []
    for entry in (info or {}).get('entries') or []:
        if entry and entry.get('id') and entry.get('title') and entry['id'] != video_id:
            songs.append((entry['title'], f"https://www.youtube.com/watch?v={entry['id']}"))
    return songs
