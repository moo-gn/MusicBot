"""Strokes songs get a Walton Goggins photo instead of the video thumbnail,
a different one each time. Delete this file to turn it off - music.py
falls back to the normal thumbnail when it can't import it.

Photos: Wikimedia Commons, Category:Walton_Goggins (CC BY-SA 2.0/3.0,
CC BY 2.0, CC0 - credits on each file's Commons page). Add or remove
urls freely; any direct image link works."""
import random
import re

_COMMONS = "https://upload.wikimedia.org/wikipedia/commons/"
PHOTOS = [
    _COMMONS + "thumb/6/68/SDCC_2015_-_Walton_Goggins_%2819106340704%29_%28cropped%29.jpg/500px-SDCC_2015_-_Walton_Goggins_%2819106340704%29_%28cropped%29.jpg",
    _COMMONS + "thumb/0/07/SDCC_2015_-_Walton_Goggins_%2819106512064%29.jpg/500px-SDCC_2015_-_Walton_Goggins_%2819106512064%29.jpg",
    _COMMONS + "thumb/0/0c/SDCC_2015_-_Walton_Goggins_%2819540972710%29.jpg/500px-SDCC_2015_-_Walton_Goggins_%2819540972710%29.jpg",
    _COMMONS + "thumb/4/44/SDCC_2015_-_Walton_Goggins_%2819733622661%29.jpg/500px-SDCC_2015_-_Walton_Goggins_%2819733622661%29.jpg",
    _COMMONS + "thumb/7/79/Walton_Goggins_March_19%2C_2014_%28cropped%29.jpg/500px-Walton_Goggins_March_19%2C_2014_%28cropped%29.jpg",
    _COMMONS + "thumb/f/f9/Walton_Goggins_by_Gage_Skidmore.jpg/500px-Walton_Goggins_by_Gage_Skidmore.jpg",
    _COMMONS + "thumb/9/9e/Walton_Goggins.jpg/500px-Walton_Goggins.jpg",
    _COMMONS + "3/3e/WaltonGoggins.jpg",
]

# The band's own channel, or a fan upload that names them in the title.
_STROKES = re.compile(r"\bthe strokes\b", re.I)

_bag = []      # shuffled photos not shown yet this round
_last = None


def is_strokes(title, data):
    channel = (data or {}).get("channel") or (data or {}).get("uploader") or ""
    return bool(_STROKES.search(title or "") or _STROKES.search(channel))


def strokes_thumbnail(title, data):
    """A Goggins photo for a Strokes song, or None for anything else. Every
    photo is shown once before any repeats, never the same one twice in a row."""
    global _last
    if not PHOTOS or not is_strokes(title, data):
        return None
    if not _bag:
        _bag.extend(random.sample(PHOTOS, len(PHOTOS)))
        if len(_bag) > 1 and _bag[-1] == _last:
            _bag[0], _bag[-1] = _bag[-1], _bag[0]
    _last = _bag.pop()
    return _last
