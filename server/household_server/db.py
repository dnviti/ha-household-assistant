"""MariaDB: one transaction for every operation, all or nothing. The server brings the schema up to date by itself."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import aiomysql
import pymysql

from .errors import ServiceError
from .languages import say
from .settings import Settings

log = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).with_name("migrations")
RETRY_S = 5
# Two writes in each other's way: deadlock, wait timeout, row changed.
CONFLICTS = {1020, 1205, 1213}
# Server errors that mean "not now": full, access denied, shutting down, read only.
ABSENT = {1040, 1044, 1045, 1049, 1053, 1203, 1290, 1927}


def _reason(err: Exception) -> str:
    """Name and number of the error; never its text, which may hold names and addresses."""
    return f"{type(err).__name__} {err.args[0]}" if isinstance(err, pymysql.err.MySQLError) and err.args else type(err).__name__


def database_unavailable() -> ServiceError:
    return ServiceError(503, "database_unavailable", say("database_unavailable"))


def _statements(sql: str) -> list[str]:
    """The statements of a file: each one ends with a semicolon at the end of a line."""
    sql = re.sub(r"^\s*--.*$", "", sql, flags=re.M)
    return [s.strip() for s in re.split(r";\s*$", sql, flags=re.M) if s.strip()]


class Database:
    def __init__(self, settings: Settings, wait_s: float = 20):
        self._settings = settings
        self._wait = wait_s
        self._pool: aiomysql.Pool | None = None
        self._opening = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.ready = False  # the schema is up to date
        self._problem = ""  # what is wrong if `migrate` fails now

    def start(self) -> None:
        self._task = asyncio.create_task(self._prepare())

    async def _prepare(self) -> None:
        """At start the database may not be there yet."""
        while True:
            try:
                return await self.migrate()
            except (pymysql.err.MySQLError, OSError, TimeoutError) as err:
                log.warning("%s (%s): trying again", self._problem, _reason(err))
                await asyncio.sleep(RETRY_S)

    def _connection(self) -> dict:
        s = self._settings
        where = {"unix_socket": s.db_socket} if s.db_socket else {"host": s.db_host, "port": s.db_port}
        return where | {"user": s.db_user, "password": s.db_password, "db": s.db_name, "charset": "utf8mb4",
                        "connect_timeout": 5, "cursorclass": aiomysql.DictCursor}

    async def migrate(self) -> None:
        """Applies, in order, the numbered files not applied yet. Repeating it does no harm."""
        self._problem = "Database not reachable"
        conn = await aiomysql.connect(**self._connection(), autocommit=True)
        self._problem = "Schema not up to date"
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT GET_LOCK('household_schema', 60) AS taken")
                if not (await cur.fetchone())["taken"]:
                    raise TimeoutError("another server is updating the schema")
                await cur.execute("SHOW TABLES LIKE 'schema_version'")
                if await cur.fetchone() is None:
                    await cur.execute(
                        "CREATE TABLE schema_version (version INT UNSIGNED NOT NULL PRIMARY KEY, "
                        "applied_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3)) ENGINE=InnoDB")
                await cur.execute("SELECT version FROM schema_version")
                applied = {r["version"] for r in await cur.fetchall()}
                files = {int(f.name[:3]): f for f in sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))}
                if unknown := applied - files.keys():
                    # An older server on a newer schema would write rows the newer one does not expect.
                    raise SystemExit(f"The database was updated by a newer version (schema {max(unknown)}): update the server.")
                for number, file in files.items():
                    if number in applied:
                        continue
                    for statement in _statements(file.read_text()):
                        try:
                            await cur.execute(statement)
                        except pymysql.err.MySQLError as err:
                            log.error("Schema: %s stopped at: %.200s (error %s)", file.name, statement, err.args[0])
                            raise
                    await cur.execute("INSERT INTO schema_version (version) VALUES (%s)", (number,))
                    log.info("Schema: applied %s", file.name)
                await cur.execute("SELECT @@innodb_ft_min_token_size AS size, @@innodb_ft_enable_stopword AS stopwords")
                r = await cur.fetchone()
                if r["size"] > 2 or r["stopwords"]:
                    log.warning("Set innodb_ft_min_token_size=2 and innodb_ft_enable_stopword=OFF in MariaDB: without them the "
                                "search misses short and common words")
        finally:
            conn.close()
        self.ready = True

    async def _connections(self) -> aiomysql.Pool:
        if not self.ready:
            raise database_unavailable()
        async with self._opening:
            if self._pool is None:
                self._pool = await aiomysql.create_pool(
                    **self._connection(), autocommit=False, minsize=0, maxsize=10, pool_recycle=1800,
                    # READ COMMITTED: after waiting on FOR UPDATE the latest version of the row is read.
                    init_command="SET SESSION time_zone='+00:00', tx_isolation='READ-COMMITTED', innodb_lock_wait_timeout=8")
            return self._pool

    @asynccontextmanager
    async def transaction(self):
        """Gives a cursor. Commits at the end; any error undoes everything."""
        conn = pool = None
        try:
            async with asyncio.timeout(self._wait):
                pool = await self._connections()
                conn = await pool.acquire()
                async with conn.cursor() as cur:
                    yield cur
                await conn.commit()
        except BaseException as err:
            if conn is not None:
                # Closing the connection undoes the transaction even when the network is silent or an answer is half read.
                conn.close()
            if isinstance(err, (pymysql.err.OperationalError, pymysql.err.InterfaceError)):
                code = err.args[0] if err.args else 0
                if code in CONFLICTS:
                    raise ServiceError(409, "conflict", say("conflict")) from err
                if code in ABSENT or not 1000 <= code < 2000:
                    raise database_unavailable() from err
                raise
            if isinstance(err, (OSError, TimeoutError)):
                raise database_unavailable() from err
            raise
        finally:
            if conn is not None:
                pool.release(conn)

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.wait([self._task])
        if self._pool is not None:
            self._pool.terminate()
            await self._pool.wait_closed()
            self._pool = None

    async def month_cost(self) -> float:
        async with self.transaction() as cur:
            await cur.execute("SELECT COALESCE(SUM(cost_usd), 0) AS cost FROM daily_usage "
                              "WHERE day >= DATE_FORMAT(UTC_DATE(), '%Y-%m-01')")
            return float((await cur.fetchone())["cost"])

    async def record_usage(self, input_tokens: int, cached: int, output_tokens: int, cost: float,
                           conversation: str | None = None) -> None:
        """In the account of the day and, when there is one, of the conversation: both or none."""
        cost = Decimal(f"{cost:.6f}")
        async with self.transaction() as cur:
            await cur.execute(
                "INSERT INTO daily_usage (day, input_tokens, cached_tokens, output_tokens, cost_usd) "
                "VALUES (UTC_DATE(), %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                "input_tokens = input_tokens + VALUES(input_tokens), cached_tokens = cached_tokens + VALUES(cached_tokens), "
                "output_tokens = output_tokens + VALUES(output_tokens), cost_usd = cost_usd + VALUES(cost_usd)",
                (input_tokens, cached, output_tokens, cost))
            if conversation is not None:
                # A conversation deleted meanwhile is gone: the cost still counts in the day.
                await cur.execute("UPDATE conversations SET cost_usd = cost_usd + %s WHERE id = %s", (cost, conversation))
