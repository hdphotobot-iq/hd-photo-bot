"""Bounded fixed-name measurements with explicit recorded/unknown coverage.
Never records command strings, messages, provider URLs, credentials or voice names.
"""
import csv
import io
import re
import time
import uuid
from datetime import datetime, timezone
from rasd_state import Invalid, DAY, valid_id

ROUTES=frozenset('start imagine forget status tasks export project voice say endtts model voice_pick voice_preview voice_use voice_menu clone_input clone_complete photo text admin gate subscribe myid task_state pending_job other'.split())
OUTCOMES=frozenset(('entered','returned','failed','denied','unavailable'))
STATES=frozenset(('received','failed','uncertain'))
DDL=(
 'CREATE TABLE IF NOT EXISTS telemetry_clock (id INTEGER PRIMARY KEY, epoch TEXT NOT NULL, start BIGINT NOT NULL, checkpoint BIGINT NOT NULL, gap BIGINT NOT NULL)',
 'CREATE TABLE IF NOT EXISTS telemetry_event (day BIGINT NOT NULL, route TEXT NOT NULL, outcome TEXT NOT NULL, n BIGINT NOT NULL, PRIMARY KEY(day,route,outcome))',
 'CREATE TABLE IF NOT EXISTS telemetry_audio (chat BIGINT NOT NULL, msg BIGINT NOT NULL, ts BIGINT NOT NULL, state TEXT NOT NULL, PRIMARY KEY(chat,msg))',
 'CREATE INDEX IF NOT EXISTS telemetry_audio_time ON telemetry_audio(ts)',
 'CREATE TABLE IF NOT EXISTS telemetry_public_audio (chat BIGINT NOT NULL, msg BIGINT NOT NULL, ts BIGINT NOT NULL, public_ref TEXT NOT NULL, PRIMARY KEY(chat,msg))',
 'CREATE TABLE IF NOT EXISTS telemetry_private (uid BIGINT NOT NULL, day BIGINT NOT NULL, first BIGINT NOT NULL, last BIGINT NOT NULL, PRIMARY KEY(uid,day))',
 'CREATE INDEX IF NOT EXISTS telemetry_private_time ON telemetry_private(day,last)',
 'CREATE TABLE IF NOT EXISTS telemetry_first (uid BIGINT PRIMARY KEY, seen BIGINT NOT NULL)',
)

def clock(): return int(time.time())

class Metrics:
    def __init__(self, store, clock_fn=clock):
        self.s,self.now=store,clock_fn
        self.epoch=uuid.uuid4().hex; self.next_clean=0; self.local_uncertain=False
        now=self.now()
        with self.s.write():
            for ddl in DDL: self.s.db.execute(ddl)
            prior=self.s.db.execute('SELECT checkpoint FROM telemetry_clock WHERE id=1').fetchone()
            if prior:
                self.s.db.execute('UPDATE telemetry_clock SET epoch=?,checkpoint=?,gap=gap+1 WHERE id=1',(self.epoch,now))
                self.s.db.execute("UPDATE telemetry_audio SET state='uncertain' WHERE state='prepared'")
            else: self.s.db.execute('INSERT INTO telemetry_clock VALUES (1,?,?,?,0)', (self.epoch, now, now))

    def _tick(self,t):
        self.s.db.execute('UPDATE telemetry_clock SET gap=gap+CASE WHEN ?-checkpoint>35 THEN 1 ELSE 0 END, checkpoint=? WHERE id=1 AND epoch=?',(t,t,self.epoch))
        if self.next_clean<=t:
            self.s.db.execute('DELETE FROM telemetry_event WHERE day<?', (t//DAY-32,))
            self.s.db.execute('DELETE FROM telemetry_audio WHERE ts<?',(t-32*DAY,))
            self.s.db.execute('DELETE FROM telemetry_public_audio WHERE ts<?',(t-32*DAY,))
            self.s.db.execute('DELETE FROM telemetry_private WHERE day<?',(t//DAY-32,))
            self.next_clean=t+DAY

    def beat(self):
        with self.s.write(): self._tick(self.now())

    def route(self,route,outcome,*,private_uid=None):
        if route not in ROUTES or outcome not in OUTCOMES: raise Invalid('Unknown metric labels')
        t=self.now(); day=t//DAY
        with self.s.write():
            self._tick(t)
            self.s.db.execute('''INSERT INTO telemetry_event VALUES (?,?,?,1) ON CONFLICT(day,route,outcome)
                              DO UPDATE SET n=telemetry_event.n+1''',(day,route,outcome))
            if valid_id(private_uid):
                self.s.db.execute('''INSERT INTO telemetry_private VALUES (?,?,?,?) ON CONFLICT(uid,day)
                    DO UPDATE SET last=CASE WHEN excluded.last>telemetry_private.last THEN excluded.last ELSE telemetry_private.last END,
                       first=CASE WHEN excluded.first<telemetry_private.first THEN excluded.first ELSE telemetry_private.first END''',(private_uid,day,t,t))
                self.s.db.execute('''INSERT INTO telemetry_first VALUES(?,?) ON CONFLICT(uid)
                    DO UPDATE SET seen=CASE WHEN excluded.seen<telemetry_first.seen THEN excluded.seen ELSE telemetry_first.seen END''',(private_uid,t))

    def prepare(self,chat,msg):
        t=self.now()
        with self.s.write():
            r=self.s.db.execute('SELECT state FROM telemetry_audio WHERE chat=? AND msg=?',(chat,msg)).fetchone()
            if r is not None:return False  # ambiguous/prepared and failed entries are not retried by replay
            self.s.db.execute("INSERT INTO telemetry_audio VALUES(?,?,?,'prepared')",(chat,msg,t))
            return True

    def settled(self,chat,msg,state,*,uid=None,public_ref=None):
        if state not in STATES: raise Invalid('Unknown receipt state')
        t=self.now()
        with self.s.write():
            r=self.s.db.execute('SELECT state FROM telemetry_audio WHERE chat=? AND msg=?',(chat,msg)).fetchone()
            if not r or r[0]!='prepared': return False
            self.s.db.execute('UPDATE telemetry_audio SET state=?,ts=? WHERE chat=? AND msg=?',(state,t,chat,msg))
            if state=='received':
                self.s.db.execute('INSERT INTO audio_ok VALUES(?,?,?,?) ON CONFLICT(chat,msg) DO NOTHING',(chat,msg,uid,t))
                if chat>0 and isinstance(public_ref,str) and re.fullmatch('[a-zA-Z0-9_-]{1,80}',public_ref):
                    self.s.db.execute('INSERT INTO telemetry_public_audio VALUES (?,?,?,?) ON CONFLICT(chat,msg) DO NOTHING',(chat,msg,t,public_ref))
            return True

    def snapshot(self,actor,saved):
        if not valid_id(actor) or actor!=self.s.owner: raise Invalid('هذه القراءة للمالك فقط.')
        end=self.now()
        with self.s.write():
            r=self.s.db.execute('SELECT epoch,start,checkpoint,gap FROM telemetry_clock WHERE id=1').fetchone()
            if r is None or r[0]!=self.epoch: raise Invalid('مصدر القياس غير متاح.')
            _,start,checkpoint,gap=r
            state={k:0 for k in ('prepared','uncertain','received','failed')}
            state.update({r[0]:r[1] for r in self.s.db.execute('''SELECT state,count(*) FROM telemetry_audio
                                                   WHERE chat>0 AND ts BETWEEN ? AND ? GROUP BY state''',(start,end))})
            windows=[]
            for d in (1,7,30):
                lo=max(start,end-d*DAY)
                active=self.s.scalar('SELECT count(DISTINCT uid) FROM telemetry_private WHERE day BETWEEN ? AND ? AND last>=? AND first<=?', (lo//DAY,end//DAY,lo,end))
                fresh=self.s.scalar('SELECT count(*) FROM telemetry_first WHERE seen BETWEEN ? AND ?',(lo,end))
                recv=self.s.scalar("SELECT count(DISTINCT chat) FROM telemetry_audio WHERE chat>0 AND state='received' AND ts BETWEEN ? AND ?",(lo,end))
                windows.append((d,int(start>end-d*DAY),active,fresh,recv))
            routes=[tuple(x) for x in self.s.db.execute('SELECT route,outcome,sum(n) FROM telemetry_event WHERE day BETWEEN ? AND ? GROUP BY route,outcome ORDER BY route,outcome',(max(start,end-30*DAY)//DAY,end//DAY))]
            ranked=[tuple(x) for x in self.s.db.execute('SELECT public_ref,count(*) FROM telemetry_public_audio WHERE ts BETWEEN ? AND ? GROUP BY public_ref ORDER BY count(*) DESC,public_ref LIMIT 8',(max(start,end-32*DAY),end))]
            bans=self.s.scalar('SELECT count(*) FROM person WHERE banned=1')
            vip=self.s.scalar('SELECT count(*) FROM person WHERE vip=1')
        cov='recorded_only' if self.local_uncertain or gap or state['uncertain'] or state['prepared'] or end-checkpoint>35 else 'no_known_gaps'
        return dict(saved_private=saved,start=start,end=end,coverage=cov,gaps=gap,windows=windows,receipts=state,routes=routes,ranked=ranked,bans=bans,vip=vip)


def csv_snapshot(s):
    out=io.StringIO(newline='')
    r=s['receipts']
    stamp=lambda n: datetime.fromtimestamp(n,timezone.utc).isoformat()
    row=dict(scope='recorded_worker_only',known_users=s['saved_private'],vip_users=s['vip'],
             successful_tts_requests=r['received'],measurement_start_utc=stamp(s['start']),
             as_of_utc=stamp(s['end']),coverage=s['coverage'],pending=r['prepared'],uncertain=r['uncertain'],
             gaps=s['gaps'],recorded_failed=r['failed'],banned_current=s['bans'],
             clone_completions=sum(n for a,b,n in s['routes'] if a=='clone_complete' and b=='returned'))
    for (_,partial,active,fresh,reached),suffix in zip(s['windows'],('24h','7d','30d')):
        for key,value in (('partial_period',partial),('private_activity',active),('first_recorded',fresh),('distinct_tts_recipients',reached)):
            row[key+'_'+suffix]=value
    writer=csv.DictWriter(out,fieldnames=list(row));writer.writeheader();writer.writerow(row)
    return out.getvalue()
