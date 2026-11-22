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
