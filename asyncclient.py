import asyncio
import logging

import aiomysql
import asyncssh

log = logging.getLogger("musicbot.db")


# Errors that mean "the link to the database is gone" rather than "the query is
# wrong". Only these are worth tearing the tunnel down and retrying for.
# ConnectionResetError / TimeoutError are OSError subclasses, listed for clarity.
CONNECTION_ERRORS = (
    asyncssh.Error,
    aiomysql.OperationalError,
    aiomysql.InterfaceError,
    aiomysql.InternalError,
    ConnectionError,
    OSError,
    EOFError,
    asyncio.TimeoutError,
    asyncio.IncompleteReadError,
    RuntimeError,          # "Cannot acquire connection after closing pool"
)


class AsyncClient:
    """MySQL over an SSH tunnel, with self-healing reconnects.

    Use `execute()` for everything. It rebuilds the tunnel and the pool if the
    connection was dropped, and never leaks a connection back into a pool it
    did not come from.
    """

    def __init__(self, ssh_host, ssh_username, ssh_password,
                 remote_bind_address, db_user, db_pass, db_name,
                 local_port=3307, keepalive_interval=None,
                 connect_timeout=15, query_timeout=20,
                 max_retries=3, pool_recycle=280, maxsize=5):

        self.ssh_host = ssh_host
        self.ssh_username = ssh_username
        self.ssh_password = ssh_password
        self.remote_bind_address = remote_bind_address
        self.db_user = db_user
        self.db_pass = db_pass
        self.db_name = db_name
        self.local_port = local_port
        self.keepalive_interval = keepalive_interval

        self.connect_timeout = connect_timeout
        self.query_timeout = query_timeout
        self.max_retries = max_retries
        self.pool_recycle = pool_recycle
        self.maxsize = maxsize

        self.tunnel = None
        self.listener = None
        self.pool = None
        self._bound_port = local_port      # port the listener actually got
        self._pool_lock = asyncio.Lock()   # serialises tunnel/pool rebuilds

    # ------------------------------------------------------------------ ssh

    async def connect_ssh_tunnel(self):
        """Establish a new SSH tunnel and its local port forward."""
        self.tunnel = await asyncio.wait_for(
            asyncssh.connect(
                self.ssh_host,
                username=self.ssh_username,
                password=self.ssh_password,
                known_hosts=None,
                keepalive_interval=self.keepalive_interval,
            ),
            timeout=self.connect_timeout,
        )

        try:
            self.listener = await self.tunnel.forward_local_port(
                '127.0.0.1', self.local_port,
                self.remote_bind_address, 3306
            )
        except OSError as e:
            # Port still held by a listener we lost track of: take any free one.
            log.warning(f"local port {self.local_port} unavailable ({e}); "
                  f"binding an ephemeral port instead")
            self.listener = await self.tunnel.forward_local_port(
                '127.0.0.1', 0, self.remote_bind_address, 3306
            )
        except BaseException:
            await self.close_ssh_tunnel()
            raise

        self._bound_port = self.listener.get_port()

    def tunnel_is_active(self):
        return self.tunnel is not None and not self.tunnel.is_closed()

    async def ensure_ssh_tunnel(self):
        """Rebuild the tunnel if it died. Caller must hold `_pool_lock`."""
        if self.tunnel_is_active():
            return
        # Every pooled connection runs through the tunnel, so the pool has to
        # go first - closing it afterwards would block on dead sockets.
        await self.close_db_pool()
        await self.close_ssh_tunnel()
        await self.connect_ssh_tunnel()

    async def close_ssh_tunnel(self):
        """Close the SSH tunnel safely, never raising."""
        tunnel, self.tunnel = self.tunnel, None
        listener, self.listener = self.listener, None

        if listener is not None:
            try:
                listener.close()
                await asyncio.wait_for(listener.wait_closed(), timeout=5)
            except Exception as e:
                log.warning(f"listener did not close cleanly: {e}")

        if tunnel is not None:
            try:
                tunnel.close()
                await asyncio.wait_for(tunnel.wait_closed(), timeout=5)
            except Exception as e:
                log.warning(f"tunnel did not close cleanly: {e}")

    # ------------------------------------------------------------------- db

    async def connect_db_pool(self):
        """Create a new database connection pool. Caller holds `_pool_lock`."""
        self.pool = await asyncio.wait_for(
            aiomysql.create_pool(
                host='127.0.0.1',
                port=self._bound_port,
                user=self.db_user,
                password=self.db_pass,
                db=self.db_name,
                autocommit=True,
                charset='utf8mb4',
                minsize=1,
                maxsize=self.maxsize,
                # Drop idle connections before the remote end reaps them, which
                # is what turns a healthy-looking pool into dead sockets.
                pool_recycle=self.pool_recycle,
                connect_timeout=self.connect_timeout,
            ),
            timeout=self.connect_timeout,
        )

    async def ensure_db_pool(self):
        """Return a live pool, rebuilding the tunnel and/or the pool if needed."""
        async with self._pool_lock:
            await self.ensure_ssh_tunnel()
            if self.pool is None or self.pool._closed or self.pool._closing:
                await self.close_db_pool()
                await self.connect_db_pool()
            return self.pool

    async def close_db_pool(self):
        """Close the DB pool safely, never raising and never hanging."""
        pool, self.pool = self.pool, None
        if pool is None:
            return
        try:
            pool.close()
            # wait_closed() blocks until every checked-out connection comes
            # back, so it must not be trusted without a timeout.
            await asyncio.wait_for(pool.wait_closed(), timeout=5)
        except Exception as e:
            log.warning(f"pool did not close cleanly ({e}); terminating it")
            try:
                pool.terminate()
            except Exception:
                pass

    # ---------------------------------------------------------------- query

    async def _run_once(self, query, args, fetch, sent):
        pool = await self.ensure_db_pool()
        conn = await pool.acquire()
        try:
            cursor = await conn.cursor()
            try:
                sent[0] = True
                await cursor.execute(query, args)
                if fetch == 'one':
                    return await cursor.fetchone()
                if fetch == 'all':
                    return [list(row) for row in await cursor.fetchall()]
                return cursor.rowcount
            finally:
                try:
                    await cursor.close()
                except BaseException:
                    # Socket is unusable - make sure it is not pooled again.
                    conn.close()
        finally:
            # Release to the pool the connection came from: `self.pool` may
            # already be a different object if a rebuild happened meanwhile.
            try:
                pool.release(conn)
            except Exception as e:
                log.warning(f"could not release connection: {e}")


    async def execute(self, query, args=None, *, fetch=None, retries=None, idempotent=True):
        """Run a query, rebuilding the connection on a dropped link.

        `fetch` is None (returns rowcount), 'one' or 'all'.
        Raises the last error only if every attempt failed.

        idempotent=False is for a write that must not run twice, such as a
        counter: a timeout after the query went out may mean it ran and only
        the answer was slow, so that one is not retried.
        """
        attempts = self.max_retries if retries is None else retries
        last_error = None

        for attempt in range(1, attempts + 1):
            sent = [False]
            try:
                return await asyncio.wait_for(
                    self._run_once(query, args, fetch, sent),
                    timeout=self.query_timeout,
                )
            except CONNECTION_ERRORS as e:
                last_error = e
                if not idempotent and sent[0] and isinstance(e, asyncio.TimeoutError):
                    log.warning(f"db write timed out after it was sent; not retrying it: {query.split()[0]}")
                    await self.drop_db_pool()
                    raise
                log.warning(f"db attempt {attempt}/{attempts} failed: "
                      f"{type(e).__name__}: {e}")
                # Drop the pool; the tunnel is only rebuilt if it is actually
                # dead, so a one-off reset costs a reconnect, not a full teardown.
                await self.drop_db_pool()
                if attempt < attempts:
                    await asyncio.sleep(min(2 ** (attempt - 1), 5))

        raise last_error

    # ---------------------------------------------------------------- close

    async def drop_db_pool(self):
        """Throw the pool away so the next query builds fresh connections."""
        async with self._pool_lock:
            await self.close_db_pool()

    async def close(self):
        """Close both SSH tunnel and DB pool."""
        async with self._pool_lock:
            await self.close_db_pool()
            await self.close_ssh_tunnel()
