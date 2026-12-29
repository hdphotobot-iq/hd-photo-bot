"""Private control state for a single Rasd process. Never opens MEM or audio files."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time

BAGHDAD = timezone(timedelta(hours=3))
DAY = 86400
DISPLAY_FIELDS = ('welcome', 'buttons', 'voices', 'text_max', 'quota', 'voice_keys', 'retired', 'welcome_override', 'menus_enabled', 'voices_enabled', 'text_limit_enabled')
MAX_ID = 2**52 - 1


class Invalid(ValueError):
    """A safe short message to be shown to the operator."""


def now():
    return int(time.time())


def stamp(ts):
    return datetime.fromtimestamp(ts, BAGHDAD).strftime('%Y-%m-%d %H:%M')


def valid_id(uid):
    return type(uid) is int and 0 < uid <= MAX_ID


def dump(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def defaults(labels):
    return dict(welcome='أهلاً 👋 اختر من الأزرار', maintenance=False, text_max=500, quota=0,
                buttons=[dict(id=k, label=v, show=True) for k, v in labels.items()],
                voice_keys=[], retired=[], voices={}, channels=[], gate=False, vip_free=False, welcome_override=False, menus_enabled=False, voices_enabled=False, text_limit_enabled=False)


class Store:
    def __init__(self, folder, owner, labels, *, pg_url=None):
        if not valid_id(owner):
            raise ValueError('Set RASD_OWNER_ID to the verified private Telegram user ID')
        self.owner = owner
        self.is_pg = pg_url is not None
        self.path = None
        if self.is_pg:
            from rasd_pg import Postgres
            self.db = Postgres(pg_url, owner, now(), dump(defaults(labels)))
        else:
            path = Path(folder)
            if not path.is_absolute() or path.is_symlink():
                raise ValueError('Choose a private absolute RASD_ADMIN_DIR')
            path.mkdir(mode=0o700, exist_ok=True)
            if (path.stat().st_mode & 0o077) or path.stat().st_uid != os.geteuid():
                raise ValueError('Use a dedicated private directory owned by this account, mode 0700')
            self.path = path / 'rasd-admin.sqlite3'
            if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
                raise ValueError('Invalid database file')
            self.db = sqlite3.connect(self.path, timeout=1, isolation_level=None)
            os.chmod(self.path, 0o600)
            self.db.row_factory = sqlite3.Row
            self.db.executescript("""
              PRAGMA journal_mode=WAL;
              PRAGMA synchronous=FULL;
              PRAGMA busy_timeout=1000;
              CREATE TABLE IF NOT EXISTS control(
                id INTEGER PRIMARY KEY CHECK (id=1), owner INTEGER, rev INTEGER,
                started INTEGER, config TEXT, previous TEXT, checkpoint TEXT, captured INTEGER);
              CREATE TABLE IF NOT EXISTS person(
                uid INTEGER PRIMARY KEY, username TEXT, first_at INTEGER, last_at INTEGER,
                banned INTEGER DEFAULT 0, vip INTEGER DEFAULT 0, exempt INTEGER DEFAULT 0,
                optin INTEGER DEFAULT 0, role TEXT DEFAULT '');
              CREATE INDEX IF NOT EXISTS by_seen ON person(last_at);
              CREATE INDEX IF NOT EXISTS by_username ON person(username);
              CREATE TABLE IF NOT EXISTS audio_ok(
                chat INTEGER, msg INTEGER, uid INTEGER, ts INTEGER, PRIMARY KEY(chat,msg));
              CREATE INDEX IF NOT EXISTS by_time ON audio_ok(ts);
              CREATE INDEX IF NOT EXISTS by_user_time ON audio_ok(uid,ts);
              CREATE TABLE IF NOT EXISTS audit(
                seq INTEGER PRIMARY KEY, ts INTEGER, actor INTEGER, event TEXT, target INTEGER);
            """)
            self.db.execute('INSERT OR IGNORE INTO control VALUES(1,?,0,?,?,NULL,NULL,NULL)',
                            (owner, now(), dump(defaults(labels))))
        self._migrate()
        r = self.control()
        if owner != r['owner']:
            self.db.close()
            raise ValueError('Owner mismatch. Refusing to grant access.')
        self.config = json.loads(r['config'])
        self.rev = r['rev']
        self.started = r['started']
        self.cleanup_at = 0

    def control(self):
        return self.db.execute('SELECT * FROM control WHERE id=1').fetchone()

    def scalar(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()[0]

    @contextmanager
    def write(self):
        # No await between BEGIN / COMMIT. All admin calls use this event loop.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def user(self, uid):
        row = self.db.execute('SELECT * FROM person WHERE uid=?', (uid,)).fetchone()
        return dict(row) if row else dict(uid=uid, username=None, first_at=None, last_at=None,
                                          banned=0, vip=0, exempt=0, optin=0, role='')

    def seen(self, uid, name):
        if not valid_id(uid):
            return
        t = now()
        name = name.lower() if name and re.fullmatch(r'[a-zA-Z0-9_]{1,32}', name) else None
        # The event is a locally received update. Never infer when the account joined Telegram.
        with self.write():
            if name:
                self.db.execute('UPDATE person SET username=NULL WHERE username=? AND uid<>?', (name, uid))
            self.db.execute("""INSERT INTO person(uid,username,first_at,last_at) VALUES(?,?,?,?)
                ON CONFLICT(uid) DO UPDATE SET username=excluded.username,
                first_at=coalesce(person.first_at,excluded.first_at), last_at=excluded.last_at""",
                            (uid, name, t, t))
            if self.cleanup_at <= t:
                self.db.execute('DELETE FROM audio_ok WHERE ts<?', (t-32*DAY,))
                self.db.execute('DELETE FROM audit WHERE ts<?', (t-90*DAY,))
                self.cleanup_at = t + DAY

    def _migrate(self):
        """Additive only: an older database gains new columns without touching existing rows."""
        try:
            if self.is_pg:
                have = self.scalar("SELECT count(*) FROM information_schema.columns WHERE table_schema='rasd_admin_v1' AND table_name='person' AND column_name='clone'")
            else:
                have = sum(1 for row in self.db.execute('PRAGMA table_info(person)') if row[1] == 'clone')
            if not have:
                self.db.execute('ALTER TABLE person ADD COLUMN clone SMALLINT DEFAULT 0')
            self.db.execute('CREATE TABLE IF NOT EXISTS rasd_clone_pending (username TEXT PRIMARY KEY)')
        except Exception:
            pass

    def register_many(self, uids):
        """Register ids the bot already remembers. Their real dates are unknown, so they stay NULL."""
        ids = [u for u in dict.fromkeys(uids) if valid_id(u)]
        if not ids:
            return 0
        before = self.scalar('SELECT count(*) FROM person')
        rows = ','.join(['(?)'] * len(ids))
        self.db.execute('INSERT INTO person(uid) VALUES ' + rows + ' ON CONFLICT(uid) DO NOTHING', tuple(ids))
        return self.scalar('SELECT count(*) FROM person') - before

    def clone_pending(self, username, enabled):
        name=(username or '').lower()
        if not re.fullmatch(r'[a-zA-Z0-9_]{1,32}', name): raise Invalid('اسم المستخدم غير صالح.')
        if enabled:
            self.db.execute('INSERT INTO rasd_clone_pending(username) VALUES(?) ON CONFLICT(username) DO NOTHING',(name,))
        else:
            self.db.execute('DELETE FROM rasd_clone_pending WHERE username=?',(name,))
        return name

    def pending_clones(self):
        return tuple(x[0] for x in self.db.execute('SELECT username FROM rasd_clone_pending ORDER BY username'))

    def claim_pending_clone(self, uid, username):
        """A grant made before the account ever wrote takes effect the first time it does."""
        name=(username or '').lower()
        if not name or not valid_id(uid): return False
        if self.db.execute('SELECT 1 FROM rasd_clone_pending WHERE username=?',(name,)).fetchone() is None: return False
        with self.write():
            self.db.execute('INSERT INTO person(uid) VALUES(?) ON CONFLICT(uid) DO NOTHING',(uid,))
            self.db.execute('UPDATE person SET clone=1 WHERE uid=?',(uid,))
            self.db.execute('DELETE FROM rasd_clone_pending WHERE username=?',(name,))
        return True

    def opt(self, uid, enabled):
        self.db.execute('UPDATE person SET optin=? WHERE uid=?', (int(enabled), uid))

    def recipients(self):
        return tuple(x[0] for x in self.db.execute(
            'SELECT uid FROM person WHERE optin=1 AND banned=0 AND first_at IS NOT NULL ORDER BY uid'))

    def legacy_roles(self, actor, offset=0):
        if not valid_id(actor) or actor != self.owner or type(offset) is not int or not 0 <= offset <= 10000000:
            raise Invalid('هذا الإجراء للمالك فقط.')
        return self.db.execute("SELECT uid,role FROM person WHERE uid<>? AND role<>'' ORDER BY uid LIMIT 9 OFFSET ?",
                               (self.owner,offset)).fetchall()

    def log(self, actor, event, target=None):
        self.db.execute('INSERT INTO audit(ts,actor,event,target) VALUES(?,?,?,?)',
                        (now(), actor, event, target))

    def change(self, actor, rev, event, *, new=None, target=None, field=None, value=None,
               save=False):
        """One revision across all edits, including changes of access. No chat text in the audit."""
        if not valid_id(actor) or actor != self.owner:
            raise Invalid('ما عندك صلاحية.')
        with self.write():
            r = self.control()
            if r is None or r['owner'] != self.owner or r['rev'] != rev or self.rev != rev:
                raise Invalid('تغيّرت الإعدادات. افتح القسم من جديد.')
            if field is not None:
                if not valid_id(target) or target == self.owner:
                    raise Invalid('هذا الحساب محمي.')
                if field == 'role':
                    if type(value) is not str or value != '' or not self.user(target)['role'] or new is not None or save:
                        raise Invalid('الأدوار القديمة قابلة للإزالة فقط.')
                    self.db.execute("UPDATE person SET role='' WHERE uid=?", (target,))
                else:
                    if field not in ('banned', 'vip', 'exempt', 'clone') or type(value) is not bool:
                        raise Invalid('تعديل هذا الحقل غير متاح.')
                    self.db.execute('INSERT INTO person(uid) VALUES(?) ON CONFLICT(uid) DO NOTHING', (target,))
                    self.db.execute(f'UPDATE person SET {field}=? WHERE uid=?', (int(value), target))
            if new is not None:
                if new['gate'] and not new['channels']:
                    raise Invalid('أضف قناة أولاً.')
                if not 1 <= new['text_max'] <= 500 or not 0 <= new['quota'] <= 10000:
                    raise Invalid('راجع حدود الاستخدام.')
                old = self.display()
                if old != self.display(new):
                    self.db.execute('UPDATE control SET previous=?', (dump(old),))
                self.db.execute('UPDATE control SET config=?', (dump(new),))
            if save:
                self.db.execute('UPDATE control SET checkpoint=?,captured=?', (dump(self.display()), now()))
            self.db.execute('UPDATE control SET rev=rev+1')
            self.log(actor, event, target)
        if new is not None:
            self.config = deepcopy(new)
        self.rev += 1
        if self.is_pg:
            self.db._rev=self.rev

    def display(self, cfg=None):
        src = cfg if cfg is not None else self.config
        return {k:src.get(k,False) for k in DISPLAY_FIELDS}

    def recover(self, key):
        if key not in ('previous', 'checkpoint') or not (data := self.control()[key]):
            raise Invalid('ماكو نسخة محفوظة.')
        fields = json.loads(data)
        if sorted(fields) != sorted(DISPLAY_FIELDS):
            raise Invalid('النسخة غير متوافقة.')
        return dict(self.config, **fields)

    def delivered(self, chat, msg, uid):
        self.db.execute('INSERT INTO audio_ok VALUES(?,?,?,?) ON CONFLICT(chat,msg) DO NOTHING', (chat, msg, uid, now()))

    def served(self, uid):
        midnight = (now()+10800)//DAY*DAY - 10800
        return self.scalar('SELECT count(*) FROM audio_ok WHERE uid=? AND ts BETWEEN ? AND ?', (uid, midnight, now()))

    def windows(self):
        end = now()
        rows = []
        for days in (1, 7, 30):
            start = max(end-days*DAY, self.started)
            def count(col):
                return self.scalar(f'SELECT count(*) FROM person WHERE {col} BETWEEN ? AND ?', (start, end))
            voices = self.db.execute('''SELECT count(DISTINCT chat),count(*) FROM audio_ok
                        WHERE chat>0 AND ts BETWEEN ? AND ?''', (start, end)).fetchone()
            rows.append((days, int(self.started > end-days*DAY), count('last_at'), count('first_at'),
                         *voices, start, end))
        return rows
