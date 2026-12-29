"""Single-writer PostgreSQL storage for control data only. No production connection on import."""
from collections.abc import Sequence
import ssl
from urllib.parse import parse_qsl, unquote, urlsplit

SCHEMA = "rasd_admin_v1"
LOCK_KEY = 174428223580201
DDL = (
    """CREATE TABLE IF NOT EXISTS control(
       id INTEGER PRIMARY KEY CHECK(id=1), owner BIGINT NOT NULL, rev BIGINT NOT NULL,
       started BIGINT NOT NULL, config TEXT NOT NULL, previous TEXT, checkpoint TEXT, captured BIGINT)""",
    """CREATE TABLE IF NOT EXISTS person(
       uid BIGINT PRIMARY KEY, username TEXT, first_at BIGINT, last_at BIGINT, banned SMALLINT DEFAULT 0,
       vip SMALLINT DEFAULT 0, exempt SMALLINT DEFAULT 0, optin SMALLINT DEFAULT 0, role TEXT DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS by_seen ON person(last_at)",
    "CREATE INDEX IF NOT EXISTS by_username ON person(username)",
    """CREATE TABLE IF NOT EXISTS audio_ok(
       chat BIGINT, msg BIGINT, uid BIGINT, ts BIGINT, PRIMARY KEY(chat,msg))""",
    "CREATE INDEX IF NOT EXISTS by_time ON audio_ok(ts)",
    "CREATE INDEX IF NOT EXISTS by_user_time ON audio_ok(uid,ts)",
    """CREATE TABLE IF NOT EXISTS audit(
       seq BIGSERIAL PRIMARY KEY, ts BIGINT, actor BIGINT, event TEXT, target BIGINT)""",
)


class StorageError(RuntimeError):
    """Never includes a connection string, underlying driver error or bound user data."""


def options(url):
    # Hostnames are verified using the system trust store. Clear text is loopback only.
    try:
        u = urlsplit(url)
        extras = parse_qsl(u.query,strict_parsing=True)
        db = unquote(u.path[1:])
        if (u.scheme not in ('postgres','postgresql') or not u.hostname or not u.username or
                not u.password or not db or '/' in db or u.fragment or len(extras)>1 or
                any(key!='sslmode' for key,value in extras)):
            raise ValueError
        mode = dict(extras).get('sslmode','verify-full')
        if mode=='disable' and u.hostname in ('127.0.0.1','::1'):
            context = False
        elif mode in ('verify-full','require'):
            context = ssl.create_default_context()
        else:
            raise ValueError
        return dict(user=unquote(u.username),password=unquote(u.password),
                    host=u.hostname,port=u.port or 5432,database=db,ssl_context=context,
                    timeout=4,application_name='rasd_admin')
    except Exception:
        raise StorageError('Invalid or unverified PostgreSQL configuration') from None


class Record(Sequence):
    """Support both row['column'] and row[0] without holding a server cursor."""
    def __init__(self, columns, values):
        self.columns, self.values = columns, tuple(values)

    def keys(self):
        return tuple(self.columns)

    def __len__(self):
        return len(self.values)

    def __getitem__(self, key):
        return self.values[self.columns[key] if isinstance(key,str) else key]


class Result:
    def __init__(self, cur):
        self.rows = []
        if cur.description:
            columns = {spec[0]: i for i,spec in enumerate(cur.description)}
            self.rows = [Record(columns, row) for row in cur.fetchall()]

    def __iter__(self):
        return iter(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class Postgres:
    def __init__(self, url, owner, started, config):
        self._url = url
        self._owner = owner
        self._rev = None
        self._conn = None
        self._in_tx = False
        self._closed = False
        self._connect((owner,started,config))

    def _run(self, sql, values=()):
        cur = self._conn.cursor()
        try:
            # Only fixed application SQL uses qmark placeholders. Values always stay bound.
            cur.execute(sql.replace('?', '%s'),values)
            return Result(cur)
        finally:
            cur.close()

    def _connect(self, seed=None):
        if self._closed:
            raise StorageError('Storage has been closed')
        import pg8000.dbapi as driver
        params = options(self._url)
        try:
            self._conn = driver.connect(**params)
            self._conn.autocommit = True
            self._run("SET statement_timeout=2500")
            self._run("SET lock_timeout=1000")
            self._run("SET idle_in_transaction_session_timeout=8000")
            self._run("SET search_path TO pg_catalog, pg_temp")
            if not self._run("SELECT pg_try_advisory_lock(?)",(LOCK_KEY,)).fetchone()[0]:
                raise StorageError("Another Rasd panel is already using this database")
            self._run('BEGIN')
            if seed:
                self._run('CREATE SCHEMA IF NOT EXISTS rasd_admin_v1')
            check = self._run("""SELECT pg_get_userbyid(nspowner)=current_user
                      FROM pg_namespace WHERE nspname=?""", (SCHEMA,)).fetchone()
            if not check or not check[0]:
                raise StorageError('Panel schema absent or not owned by the current role')
            if seed:
                self._run('REVOKE ALL ON SCHEMA rasd_admin_v1 FROM PUBLIC')
            self._run("SET search_path TO rasd_admin_v1, pg_catalog, pg_temp")
            if seed:
                for stmt in DDL:
                    self._run(stmt)
                self._run("""INSERT INTO control(id,owner,rev,started,config)
                    VALUES(1,?,0,?,?) ON CONFLICT(id) DO NOTHING""",seed)
            r=self._run('SELECT owner,rev FROM control WHERE id=1').fetchone()
            if not r or r[0]!=self._owner:
                raise StorageError("Owner mismatch or missing panel state")
            if self._rev is not None and r[1]!=self._rev:
                raise StorageError("State revision changed. Reopen with the persisted configuration.")
            self._run("COMMIT")
            self._rev=r[1]
        except BaseException as err:
            self._disconnect()
            if isinstance(err,StorageError):
                raise
            raise StorageError("Could not verify PostgreSQL panel storage") from None

    def _disconnect(self):
        conn,self._conn=self._conn,None
        self._in_tx=False
        if conn is not None:
            try: conn.close()
            except Exception: pass

    def close(self):
        self._disconnect()
        self._closed=True

    def execute(self, sql, values=()):
        if self._conn is None:
            if self._in_tx:
                raise StorageError("Transaction unavailable")
            self._connect()
        try:
            if sql=='BEGIN IMMEDIATE':
                result = self._run('BEGIN')
                self._in_tx=True
                return result
            if sql=='SELECT * FROM control WHERE id=1' and self._in_tx:
                sql += ' FOR UPDATE'
            return self._run(sql, values)
        except Exception:
            self._disconnect()
            raise StorageError("PostgreSQL operation unavailable") from None

    def commit(self):
        if not self._in_tx:
            raise StorageError("No active transaction")
        self.execute('COMMIT')
        self._in_tx=False

    def rollback(self):
        if self._conn is not None and self._in_tx:
            self.execute('ROLLBACK')
        self._in_tx=False
