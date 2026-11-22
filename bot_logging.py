"""Logging setup, kept out of main_driver so it stays one import to remove.

Writes to %LOCALAPPDATA%\musicbot\musicbot.log (override with $MUSICBOT_LOG),
never inside the repo. Everything at DEBUG goes to the file, INFO to the console.
"""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def log_path():
    override = os.getenv('MUSICBOT_LOG')
    if override:
        return Path(override)
    base = os.getenv('LOCALAPPDATA') or os.getenv('XDG_STATE_HOME') or Path.home()
    return Path(base) / 'musicbot' / 'musicbot.log'


def setup_logging():
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        '%(asctime)s %(levelname)-8s %(name)s: %(message)s', '%Y-%m-%d %H:%M:%S')

    file_handler = RotatingFileHandler(
        path, maxBytes=5_000_000, backupCount=3, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(file_handler)
    root.addHandler(console)

    # Third-party chatter that would otherwise bury the interesting lines.
    logging.getLogger('discord').setLevel(logging.INFO)
    logging.getLogger('discord.http').setLevel(logging.WARNING)
    logging.getLogger('discord.gateway').setLevel(logging.INFO)
    logging.getLogger('asyncssh').setLevel(logging.INFO)
    logging.getLogger('aiomysql').setLevel(logging.INFO)

    return path


def asyncio_exception_handler(loop, context):
    exc = context.get('exception')
    # asyncio shutting down a socket the peer already reset. Unreachable from
    # any except: block of ours and nothing to recover from - keep it out of
    # the way so real failures stand out.
    if isinstance(exc, ConnectionResetError) and '_call_connection_lost' in str(context.get('handle', '')):
        logging.getLogger('asyncio').debug('socket already closed by peer: %r', exc)
        return
    logging.getLogger('asyncio').error(
        'unhandled asyncio error: %s', context.get('message', ''), exc_info=exc)
