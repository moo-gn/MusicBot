from asyncclient import AsyncClient 
import embeds as  qb

import sys
sys.path.append("..")
import credentials

# start the connection to pythonanywhere
client = AsyncClient(	
							ssh_host=(credentials.ssh_website),
							ssh_username=credentials.ssh_username, 
							ssh_password=credentials.ssh_password,
							remote_bind_address=credentials.remote_bind_address,
							local_port= 3306,
							db_user=credentials.db_user,
							db_pass=credentials.db_passwd,
							db_name=credentials.db,
							keepalive_interval=30,
						)

DB_UNREACHABLE = "**[DATABASE]** couldn't reach the database, try again in a moment"


async def db_add_song(song: str, link: str,):
	"""
	Adds a song to the database. If the song exists it increments its uses by 1

	Never raises: playback must not depend on the database being up.
	"""
	try:
		await client.execute("""
			INSERT INTO music (song, uses, link)
			VALUES (%s, 1, %s)
			ON DUPLICATE KEY UPDATE uses = uses + 1;
			""", (song, link))
	except Exception as e:
		print(f"[DB] could not record '{song}': {type(e).__name__}: {e}")

async def random_songs(ctx, amount = 5):
	"""
	Returns up to `amount` random [song, link] pairs, or [] if the db is down.
	"""
	try:
		return await client.execute(
			"SELECT song,link FROM music WHERE uses > 2 AND blacklisted=0 ORDER BY rand() LIMIT %s;",
			(amount,), fetch='all')
	except Exception as e:
		print(f"[DB] random_songs failed: {type(e).__name__}: {e}")
		await ctx.send(embed=qb.send_msg(DB_UNREACHABLE))
		return []
	
async def artist_songs(ctx, msg, amount = 10):
	"""
	Returns up to `amount` [song, link] pairs for an artist, or [] if none.
	"""
	try:
		data = await client.execute(
			"SELECT song,link FROM music WHERE song LIKE %s ORDER BY rand() LIMIT %s;",
			(f"%{msg}%", amount), fetch='all')
	except Exception as e:
		print(f"[DB] artist_songs failed: {type(e).__name__}: {e}")
		await ctx.send(embed=qb.send_msg(DB_UNREACHABLE))
		return []

	if not data:
		await ctx.send(embed=qb.send_msg('**[ERROR 404]** artist not found'))
	return data

async def blacklist(ctx, msg):
	"""
	Toggles the blacklist flag of a song.
	"""
	try:
		result = await client.execute(
			"SELECT blacklisted FROM music WHERE song=%s;", (msg,), fetch='one')
		if not result:
			await ctx.send(embed=qb.send_msg(f"{msg} doesn't exist in The Database"))
			return

		blacklisted = result[0] ^ 1
		await client.execute(
			"UPDATE music SET blacklisted=%s WHERE song=%s;", (blacklisted, msg))
	except Exception as e:
		print(f"[DB] blacklist failed: {type(e).__name__}: {e}")
		await ctx.send(embed=qb.send_msg(DB_UNREACHABLE))
		return

	if blacklisted:
		await ctx.send(embed=qb.send_msg(f"Blacklisted {msg}!"))
	else:
		await ctx.send(embed=qb.send_msg(f"removed {msg} from Blacklist!"))

async def get_blacklist(ctx):
	"""
	Returns every blacklisted song, or [] if the db is down.
	"""
	try:
		return await client.execute(
			"SELECT song FROM music WHERE blacklisted=1 ORDER BY song;", fetch='all')
	except Exception as e:
		print(f"[DB] get_blacklist failed: {type(e).__name__}: {e}")
		await ctx.send(embed=qb.send_msg(DB_UNREACHABLE))
		return []

# play_events is written live from here on. Each row is keyed on the id of the
# bot message that announced it - the same key collect_plays used to rebuild the
# history - so the history and the live rows can overlap without double counts.
async def db_log_event(message_id, ts, channel_id, user_id, user_name, action, song):
	"""
	Appends one row to play_events. Returns whether it was stored.

	Never raises: like db_add_song, playback must not depend on it.
	"""
	try:
		await client.execute("""
			INSERT IGNORE INTO play_events
				(message_id, ts, channel_id, user_id, user_name, action, song)
			VALUES (%s, %s, %s, %s, %s, %s, %s);
			""", (message_id, ts, channel_id, user_id, user_name, action, song))
		return True
	except Exception as e:
		print(f"[DB] could not log {action} '{song}': {type(e).__name__}: {e}")
		return False

# A like is a state, not a tally: one per person and song, removed on unlike.
async def db_has_liked(user_id, song):
	"""
	True or False, or None if the db is down.
	"""
	try:
		row = await client.execute(
			"SELECT 1 FROM play_events WHERE user_id=%s AND song=%s AND action='like' LIMIT 1;",
			(user_id, song), fetch='one')
		return row is not None
	except Exception as e:
		print(f"[DB] like lookup failed: {type(e).__name__}: {e}")
		return None

async def db_unlike(user_id, song):
	"""
	Removes a person's like of a song. Returns whether it worked.
	"""
	try:
		await client.execute(
			"DELETE FROM play_events WHERE user_id=%s AND song=%s AND action='like';",
			(user_id, song))
		return True
	except Exception as e:
		print(f"[DB] unlike failed: {type(e).__name__}: {e}")
		return False

async def db_blacklisted_links():
	"""
	Links of blacklisted songs, to keep them out of YouTube's suggestions too.
	An empty set if the db is down.
	"""
	try:
		return {row[0] for row in await client.execute(
			"SELECT link FROM music WHERE blacklisted=1 AND link IS NOT NULL;", fetch='all')}
	except Exception as e:
		print(f"[DB] blacklist lookup failed: {type(e).__name__}: {e}")
		return set()

# Suggestions. Every deliberate request counts for all time, and one made in
# the last RECENT_DAYS counts RECENT_BOOST more on top - with 9, about two
# thirds of the dropdown comes from the last month and the rest from history.
# For "For you" the person's own requests count PERSONAL_WEIGHT times: at 10
# only about a third of their list matches the server's (at 3 it was half).
# Skips count against a song with the same weights. Queue advances and
# autoplay carry no user and are left out: nobody chose them. The pool is
# larger than the ten shown because each pick slides the next one in.
RECENT_DAYS = 30
RECENT_BOOST = 9
PERSONAL_WEIGHT = 10
SUGGESTION_POOL = 100

async def db_suggestions(user_id=None):
	"""
	Returns up to SUGGESTION_POOL (song, link, score, recent_requests) rows,
	best first, or [] if the db is down. user_id None means nobody in
	particular asked for the current song, so no one's taste is favoured.
	"""
	try:
		return await client.execute("""
			SELECT m.song, m.link, s.score, s.recent
			FROM (
				SELECT song,
					SUM((1 + %s * (ts >= UTC_TIMESTAMP() - INTERVAL %s DAY))
						* IF(user_id = %s, %s, 1)
						* IF(action = 'skip', -1, 1)) AS score,
					SUM(action <> 'skip' AND ts >= UTC_TIMESTAMP() - INTERVAL %s DAY) AS recent
				FROM play_events
				WHERE user_id IS NOT NULL
				  AND action IN ('play', 'queue', 'next', 'skipto', 'like', 'skip')
				GROUP BY song
				HAVING score > 0
				ORDER BY score DESC
				LIMIT %s
			) s
			JOIN music m ON m.song = CONVERT(s.song USING utf8)
			WHERE COALESCE(m.blacklisted, 0) = 0 AND m.link IS NOT NULL AND m.link <> ''
			ORDER BY s.score DESC;
			""", (RECENT_BOOST, RECENT_DAYS, user_id, PERSONAL_WEIGHT, RECENT_DAYS, SUGGESTION_POOL),
			fetch='all')
	except Exception as e:
		print(f"[DB] suggestions failed: {type(e).__name__}: {e}")
		return []
