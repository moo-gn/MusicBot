Music bot created by Ghaith, Hamdan, Zuair, and Hussain to enjoy listening to music at our server. Tested by Bafarat.

## What it does

- Plays YouTube in voice with `.p` or `/play`; every command works with `.` or as a slash command.
- A now playing panel with pause, skip, loop, shuffle, autoplay and likes, plus suggestions
  picked from what the people in the call actually listen to (and a private "For you" list).
- Only people in the bot's voice channel can use the panel.
- Offers a replacement when a song's video is gone from YouTube.
- Strokes songs get a Walton Goggins picture.

## Running it

```
pip install -r requirements.txt
python run.py
```

`run.py` updates yt-dlp first (a stale yt-dlp is what usually breaks playback), then starts the bot.
It needs a `credentials.py` with the bot token and database details in the folder above the repo (it is not in the repo).
Age-restricted videos are retried with the YouTube cookies from Firefox, so keep Firefox signed in to
YouTube on the machine running the bot - without it those songs just get skipped.
