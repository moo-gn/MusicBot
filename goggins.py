"""Strokes songs get a Walton Goggins picture instead of the video thumbnail,
a different one each time. Delete this file to turn it off - music.py
falls back to the normal thumbnail when it can't import it.

Pictures come from two places, both read fresh for every pick:
  - goggins_pics/ next to this file: drop any png/jpg/gif/webp in. Each one
    is sent with the panel as an attachment, so it never expires.
  - URLS below: direct image links (free photos from Wikimedia Commons,
    Category:Walton_Goggins - credits on each file's Commons page).
    Don't paste Discord attachment links here: they expire after a day."""
import os
import random
import re

import discord

FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "goggins_pics")
_IMAGE = (".png", ".jpg", ".jpeg", ".gif", ".webp")

_COMMONS = "https://upload.wikimedia.org/wikipedia/commons/"
URLS = [
    _COMMONS + "thumb/f/f9/Walton_Goggins_by_Gage_Skidmore.jpg/500px-Walton_Goggins_by_Gage_Skidmore.jpg",
    _COMMONS + "thumb/7/79/Walton_Goggins_March_19%2C_2014_%28cropped%29.jpg/500px-Walton_Goggins_March_19%2C_2014_%28cropped%29.jpg",
    _COMMONS + "thumb/9/9e/Walton_Goggins.jpg/500px-Walton_Goggins.jpg",
    _COMMONS + "thumb/6/68/SDCC_2015_-_Walton_Goggins_%2819106340704%29_%28cropped%29.jpg/500px-SDCC_2015_-_Walton_Goggins_%2819106340704%29_%28cropped%29.jpg",
    _COMMONS + "3/3e/WaltonGoggins.jpg",
]

# The band's own channel, or a fan upload that names them in the title.
_STROKES = re.compile(r"\bthe strokes\b", re.I)

_bag = []      # shuffled pictures not shown yet this round
_last = None


def is_strokes(title, data):
    channel = (data or {}).get("channel") or (data or {}).get("uploader") or ""
    return bool(_STROKES.search(title or "") or _STROKES.search(channel))


def _pictures():
    try:
        files = [os.path.join(FOLDER, name) for name in sorted(os.listdir(FOLDER))
                 if name.lower().endswith(_IMAGE)]
    except OSError:
        files = []
    return files + URLS


def _pick():
    """Every picture once before any repeats, never the same twice in a row.
    Pictures added mid-round join the next round; deleted ones are skipped."""
    global _last
    current = _pictures()
    present = set(current)
    while _bag and _bag[-1] not in present:
        _bag.pop()
    if not _bag:
        _bag.extend(random.sample(current, len(current)))
        if len(_bag) > 1 and _bag[-1] == _last:
            _bag[0], _bag[-1] = _bag[-1], _bag[0]
    if not _bag:
        return None
    _last = _bag.pop()
    return _last


def strokes_thumbnail(title, data):
    """(thumbnail url, discord.File to send with it or None) for a Strokes
    song; (None, None) for anything else."""
    if not is_strokes(title, data):
        return None, None
    picture = _pick()
    if picture is None:
        return None, None
    if picture in URLS:
        return picture, None
    name = "goggins" + os.path.splitext(picture)[1].lower()
    return f"attachment://{name}", discord.File(picture, filename=name)
