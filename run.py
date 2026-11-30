"""Update yt-dlp, then start the bot. `python run.py`

Everything runs through sys.executable, so pip always matches the interpreter
you launched this with rather than whatever `pip` happens to be on PATH.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def py(*args):
    return subprocess.call([sys.executable, *args])


# Outside a venv, install into the user site: that is where yt-dlp lives on
# the bot's machine, and writing to the global install needs admin (pip fails
# with WinError 5 and keeps the old version). A venv refuses --user.
USER = [] if sys.prefix != sys.base_prefix else ["--user"]


if "--no-update" not in sys.argv:
    print("[run] checking yt-dlp", flush=True)
    if py("-m", "pip", "install", *USER, "-U", "--quiet", "--disable-pip-version-check", "yt-dlp[default]"):
        print("[run] update did not finish cleanly; continuing with what is installed", flush=True)

# pip removes before it installs, so a failed upgrade can leave nothing behind.
if py("-c", "import yt_dlp"):
    print("[run] yt_dlp will not import, repairing", flush=True)
    py("-m", "pip", "install", *USER, "--force-reinstall", "--quiet", "--disable-pip-version-check", "yt-dlp[default]")
    if py("-c", "import yt_dlp"):
        sys.exit("[run] yt-dlp is broken, not starting the bot")

version = subprocess.check_output(
    [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"], text=True).strip()
print(f"[run] yt-dlp {version}", flush=True)

env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
sys.exit(subprocess.call([sys.executable, "main_driver.py"], cwd=HERE, env=env))
