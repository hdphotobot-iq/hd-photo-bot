"""Rasd /admin: private Telegram UI in the existing application, no second poller."""
import asyncio
from copy import deepcopy
import csv
from dataclasses import asdict, dataclass
import io
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from telegram import ForceReply, InlineKeyboardButton as Key, InlineKeyboardMarkup as Grid
from telegram import ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, TypeHandler
from rasd_state import Store, Invalid, stamp, valid_id
from rasd_metrics import Metrics, ROUTES, csv_snapshot
from channel_checks import Channel, ChannelCheck, eligibility, validate_channel

SECTIONS = {
    'stats':'📊 الإحصائيات', 'users':'👥 المستخدمون',
    'gate':'📢 الاشتراك الإجباري', 'voice':'🎙 الأصوات',
    'keys':'🔘 أزرار البوت', 'cast':'📨 الإذاعة',
    'prefs':'⚙️ الإعدادات', 'staff':'👤 صلاحيات المالك',
    'lock':'🛡 الأمان', 'backup':'💾 نسخ الإعدادات',
    'health':'📡 الاستضافة', 'audit':'📋 سجل العمليات',
}
LABEL = '🛠 لوحة التحكم'
PROMPT = '🛠 إدخال خاص بالإدارة'
LOCKED = {LABEL, 'لوحة التحكم', 'لوحة الإدارة'}
PREFIX = 'ra:'
VERIFY = 'rg:check'
DRAFT_TTL = 180
INPUT_TTL = 300


def b(label, route):
    data = PREFIX + route
    if len(data.encode()) > 64:
        raise Invalid('تعذّر فتح الزر.')
    return Key(label, callback_data=data)


def pairs(items):
    return [items[i:i+2] for i in range(0, len(items), 2)]


def switch(value):
    return 'مفعّل' if value else 'متوقف'


def label(text, limit=32):
    if (not 1 <= len(text) <= limit or text.startswith('/') or text in LOCKED
            or re.search(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', text)):
        raise Invalid(f'اكتب اسماً واضحاً بسطر واحد، لحد {limit} حرف.')
    return text


def numeric(text, maximum, minimum=0):
    if not re.fullmatch(r'\d{1,16}', text) or not minimum <= int(text) <= maximum:
        raise Invalid(f'اكتب رقم بين {minimum} و{maximum}.')
    return int(text)


def private(u):
    x, y, msg = u.effective_user, u.effective_chat, u.effective_message
    return bool(x and y and msg and y.type == 'private' and type(y.id) is int and y.id == x.id and valid_id(x.id)
                and not x.is_bot and not getattr(msg, 'sender_chat', None))


@dataclass
class Draft:
    token: str
    rev: int
    expires: float
    scope: str
    summary: str
    change: dict
    audience: tuple = ()
    message: str = ''


class Admin:
    private_voices = True
    def __init__(self, folder, owner, labels, catalogue, count_saved, *, pg_url=None):
        self.store = Store(folder, owner, labels, pg_url=pg_url)
        try:
            self.metrics = Metrics(self.store)
        except BaseException:
            self.store.db.close()
            raise
        self.owner, self.labels = owner, labels
        self.catalogue, self.count_saved = catalogue, count_saved
        self.pending, self.drafts, self.searches = {}, {}, {}
        self.voice_defaults = []
        self.sending = None
        self.outcome = 'بعد ماكو إرسال بهذه الجلسة.'
        self.started = time.monotonic()
        self.inflight = set()
        self.ui_lock = asyncio.Lock()
        self.sweep_at = 0.0

    @classmethod
    def configured(cls, labels, catalogue, count_saved):
        oid = os.environ.get('RASD_OWNER_ID','')
        folder = os.environ.get('RASD_ADMIN_DIR','')
        if not re.fullmatch(r'[1-9][0-9]{0,15}', oid):
            raise RuntimeError('Verified numeric RASD_OWNER_ID required')
        mode = os.environ.get('RASD_ADMIN_STORAGE', 'sqlite' if folder else '')
        if mode=='postgres':
            url = os.environ.get('RASD_ADMIN_PG_URL') or os.environ.get('DATABASE_URL')
            if not url:
                raise RuntimeError('PostgreSQL URL required. No filesystem fallback.')
            return cls(None, int(oid), labels, catalogue, count_saved, pg_url=url)
        if mode=='sqlite' and folder:
            return cls(folder, int(oid), labels, catalogue, count_saved)
        raise RuntimeError('Choose explicit PostgreSQL storage or a durable private SQLite directory.')

    def install(self, application):
        application.add_handler(TypeHandler(Update, self.before, block=True), group=-100)

    @property
    def cfg(self):
        return self.store.config

    def allowed(self, uid):
        return tuple(SECTIONS) if valid_id(uid) and uid == self.owner else ()

    def is_owner_chat(self, update, uid):
        return bool(private(update) and self.allowed(uid)
                    and update.effective_user.id == uid == update.effective_chat.id)

    def require_owner_chat(self, update, uid):
        if not self.is_owner_chat(update, uid):
            raise Invalid('الدخول للمالك بالخاص فقط.')

    def keyboard(self, u):
        rows = pairs([item['label'] for item in self.cfg['buttons'] if item['show']])
        if private(u) and self.allowed(u.effective_user.id):
            rows.append([LABEL])
        if not rows:
            from telegram import ReplyKeyboardRemove
            return ReplyKeyboardRemove()
        return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)

    def resolve(self, text):
        return next((v for v in self.cfg['buttons'] if v['show'] and v['label'] == text), None)

    def canonical(self, text):
        item = self.resolve(text)
        return self.labels.get(item['id'], text) if item else text

    def voice_layout(self, cfg=None):
        source = self.cfg if cfg is None else cfg
        return source['voice_keys'] or deepcopy(self.voice_defaults)

    def voice_rows(self, counts, clone_enabled):
        result = []
        for item in self.voice_layout():
            if not item['show']:
                continue
            route, title = item['route'], item['label']
            if route == 't:c' and not clone_enabled:
                continue
            if route.startswith('t:d:'):
                count = counts.get(route[4:],0)
                if count == 0:
                    continue
                title += f' ({count})'
            result.append(Key(title,callback_data=route))
        if not result:
            result.append(Key('إنهاء وضع الصوت',callback_data='t:x'))
        return Grid(pairs(result))

    def renamed_results(self, query, dialect):
        match = query.strip().casefold()
        ids = {k for k,v in self.cfg['voices'].items() if match and not v.get('hidden')
               and match in (v.get('name') or '').casefold()}
        if not ids:
            return []
        return [v for v in self.catalogue() if v['id'] in ids and (not dialect or v['dl']==dialect)]

    def hidden(self, voice_id):
        return self.cfg['voices'].get(voice_id, {}).get('hidden', False)

    def named(self, vid, default):
        return self.cfg['voices'].get(vid, {}).get('name') or default

    def project(self, voices):
        # Public metadata is projected at read time. No changes to the catalogue or private samples.
        rows = [dict(v, t=self.named(v['id'], v['t'])) for v in voices if not self.hidden(v['id'])]
        return sorted(rows, key=lambda v: not self.cfg['voices'].get(v['id'], {}).get('top', False))

    async def tell(self, u, text, rows=None, back='home'):
        rows = list(rows or [])
        if back:
            last = [] if back == 'home' else [b('رجوع', back)]
            rows.append(last + [b('🏠 لوحة التحكم', 'home')])
        mk = Grid(rows) if rows else None
        if u.callback_query:
            try:
                await u.callback_query.edit_message_text(text, reply_markup=mk, disable_web_page_preview=True)
                return
            except BadRequest as e:
                if 'not modified' in str(e).lower():
                    return
        await u.effective_message.reply_text(text, reply_markup=mk, disable_web_page_preview=True,
                                             protect_content=True)

    async def notice(self, u, text):
        if u.callback_query:
            await u.callback_query.answer(text[:180], show_alert=True)
        else:
            await u.effective_message.reply_text(text)

    async def gate(self, bot, uid):
        user = self.store.user(uid)
        channels = [Channel(**ch) for ch in self.cfg['channels']]
        result, missing = await eligibility(bot, uid, channels, enabled=self.cfg['gate'],
            owner_id=self.owner, explicit_exempt=(uid,) if user['exempt'] else (),
            vip_exempt=self.cfg['vip_free'], is_vip=user['vip'])
        return result, [ch for ch in channels if ch.id in missing]

    def note(self, route, outcome, uid=None):
        try:
            self.metrics.route(route,outcome,private_uid=uid)
        except Exception:
            self.metrics.local_uncertain=True
            logging.warning('Rasd measurement unavailable')

    def activity_label(self, u):
        text=(u.message.text or '').strip() if u.message else ''
        original=u.message.reply_to_message if u.message else None
        if original and (original.text or '').startswith(PROMPT):return 'admin'
        if private(u) and u.effective_user.id in self.pending and not u.callback_query:return 'admin'
        if text.startswith('/'):
            verb=text.split()[0][1:].split('@')[0].lower()
            return verb if verb in ROUTES else 'admin' if verb.startswith('admin_') else 'other'
        q=u.callback_query
        if q:
            return {'ra:':'admin','ca:':'admin','rg:':'gate','v:':'voice_pick','p:':'voice_preview',
                    'u:':'voice_use','m:':'model','t:':'voice_menu'}.get((q.data or '')[:3] if (q.data or '')[:3] in ('ra:','ca:','rg:') else (q.data or '')[:2],'other')
        if u.message and u.message.photo:return 'photo'
        if u.message and (u.message.voice or u.message.audio):return 'clone_input'
        return 'admin' if text in LOCKED else 'text' if text else 'other'

    async def before(self, u, c):
        # An error in policy must never fall through to the expensive or privileged handlers.
        label=self.activity_label(u)
        self.note(label,'entered',u.effective_user.id if private(u) and label!='admin' else None)
        try:
            consumed = await self.route(u, c)
        except ApplicationHandlerStop:
            raise
        except Exception as e:
            logging.warning('Rasd control unavailable (%s)', type(e).__name__)
            self.note(label,'unavailable')
            try:
                if u.effective_message:
                    await self.notice(u, 'تعذّر إكمال الطلب. جرّب بعد شوي.')
            except Exception:
                pass
            consumed = True
        if consumed:
            raise ApplicationHandlerStop

    async def route(self, u, c):
        person, chat, msg, q = u.effective_user, u.effective_chat, u.effective_message, u.callback_query
        if not (q or u.message) or not person or person.is_bot or not chat or not msg:
            return True
        uid, direct = person.id, private(u)
        t = time.monotonic()
        if self.sweep_at <= t:
            for who,draft in list(self.drafts.items()):
                if draft.expires <= t:
                    self.drafts.pop(who,None)
            for who,info in list(self.pending.items()):
                if info[2] <= t:
                    self.pending.pop(who,None)
            self.sweep_at = t + 30.0
        if chat.type == 'private' and not direct:
            return True
        raw = ((u.message.text or '').strip() if u.message else '')
        cmd = raw.split()[0].split('@')[0].lower() if raw.startswith('/') else ''
        data = (q.data or '') if q else ''
        last = u.message.reply_to_message if u.message else None
        special = bool(last and (last.text or '').startswith(PROMPT))
        if direct and cmd == '/unsubscribe':
            self.store.opt(uid, False)
            await self.notice(u, 'تم إيقاف رسائل الإذاعة.')
            return True
        if direct and cmd == '/myid':
            await self.notice(u, f'رقم حسابك في تليگرام هو {uid}')
            return True
        if cmd.startswith('/admin_') or data.startswith('ca:'):
            if q or direct:
                await self.notice(u, 'هذا المدخل القديم غير متاح.')
            return True
        admin = (cmd in ('/admin','/cancel') or data.startswith(PREFIX) or raw in LOCKED
                 or special or (direct and uid in self.pending and not q))
        if admin:
            if direct and not self.allowed(uid):
                self.pending.pop(uid,None)
                self.drafts.pop(uid,None)
            if not self.is_owner_chat(u,uid):
                if q or direct:
                    await self.notice(u, 'هذا الخيار مخصّص للإدارة.')
                return True
            if q:
                try:
                    await q.answer()
                except TelegramError:
                    pass
            async with self.ui_lock:
                try:
                    self.require_owner_chat(u,uid)
                    live = self.store.control()
                    if live is None or live['owner'] != self.owner or live['rev'] != self.store.rev:
                        raise RuntimeError('Persisted owner or control revision unavailable')
                    if q:
                        route = data[len(PREFIX):]
                    elif cmd in ('/admin', '/cancel') or raw in LOCKED:
                        route = 'home'
                    else:
                        await self.input(u, c, uid, raw)
                        return True
                    self.pending.pop(uid, None)
                    if not route.startswith('ok:'):
                        self.drafts.pop(uid, None)
                    await self.menu(u, c, uid, route)
                except (Invalid, ValueError, IndexError, KeyError) as e:
                    msg = str(e) if isinstance(e, Invalid) else 'الزر قديم. افتح القسم من جديد.'
                    await self.tell(u, '⚠️ ' + msg)
            return True
        x = self.store.user(uid)
        if x['banned']:
            self.note(self.activity_label(u),'denied')
            await self.notice(u, 'استخدام البوت متوقّف لهذا الحساب.')
            return True
        if self.cfg['maintenance'] and uid != self.owner:
            await self.notice(u, 'رصد حالياً بالصيانة. جرّب بعد شوي.')
            return True
        if direct:
            self.store.seen(uid, person.username)
        # Recheck config after the network await; a simultaneous ban must take effect immediately.
        revision = self.store.rev
        state, need = await self.gate(c.bot, uid)
        if revision != self.store.rev:
            await self.notice(u, 'تغيّر الإعداد. أعد المحاولة.')
            return True
        if state != 'allowed':
            self.note(self.activity_label(u),'unavailable' if state=='unavailable' else 'denied')
            if q:
                await q.answer('بعدك تحتاج تشترك.' if need else 'تعذّر تأكيد الاشتراك.')
            rows = [[Key(ch.label,url=ch.join_url)] for ch in need]
            rows.append([Key('✅ تحقّق من اشتراكي', callback_data=VERIFY)])
            if direct:
                await msg.reply_text('اشترك بالقنوات التالية حتى تگدر تستخدم رصد.' if need
                                     else 'ما گدرت أتأكد من الاشتراك. جرّب من جديد.',
                                     reply_markup=Grid(rows), disable_web_page_preview=True)
            elif not q:
                await msg.reply_text('افتح البوت بالخاص وتحقّق من الاشتراك.')
            return True
        if data == VERIFY:
            await q.answer('تم التحقق ✅')
            if direct:
                await msg.reply_text(self.cfg['welcome'], reply_markup=self.keyboard(u))
            return True
        if cmd == '/subscribe' and direct:
            self.store.opt(uid, True)
            await self.notice(u, 'اشتركت بإعلانات رصد. للإلغاء اضغط /unsubscribe')
            return True
        if data[:2] in ('v:', 'p:', 'u:') and self.hidden(data[2:]):
            await self.notice(u, 'الصوت مخفي حالياً. اختار صوت ثاني.')
            return True
        if raw:
            item = self.resolve(raw)
            if item and item.get('reply'):
                await msg.reply_text(item['reply'], disable_web_page_preview=True)
                return True
            if not item and (raw in self.labels.values() or raw in self.cfg['retired'] or
                             any(raw == v['label'] for v in self.cfg['buttons'])):
                await self.notice(u, 'تغيّرت الأزرار. حدّث القائمة عبر /start')
                return True
        return False

    def claim(self, u):
        """Reserve one request per input message, including overlapping updates. Two takes count once."""
        uid, chat, msg = u.effective_user.id, u.effective_chat.id, u.message.message_id
        x = self.store.user(uid)
        if x['banned'] or (self.cfg['maintenance'] and uid != self.owner):
            raise Invalid('الطلب غير متاح.')
        pair = (chat, msg, uid)
        if pair in self.inflight or self.store.scalar('SELECT count(*) FROM audio_ok WHERE chat=? AND msg=?', (chat,msg)):
            raise Invalid('هذا الطلب قيد التنفيذ أو تم تسليمه.')
        limit = self.cfg['quota']
        busy = sum(k[2] == uid for k in self.inflight)
        if limit and uid != self.owner and not x['vip'] and self.store.served(uid)+busy >= limit:
            raise Invalid('وصلت حد طلبات الصوت لليوم. يتجدد بنص الليل بتوقيت بغداد.')
        if not self.metrics.prepare(chat,msg):
            raise Invalid('هذا الطلب مسجّل وما نعيده تلقائياً.')
        self.inflight.add(pair)
        return pair

    def receipt(self,pair,state,*,public_ref=None):
        try:
            self.metrics.settled(pair[0],pair[1],state,uid=pair[2],public_ref=public_ref)
        except Exception:
            self.metrics.local_uncertain=True
            logging.warning('Rasd receipt unavailable; not replayed')

    def finish(self, pair, public_ref=None):
        self.receipt(pair,'received',public_ref=public_ref)

    async def ask(self, u, uid, route, question):
        self.require_owner_chat(u,uid)
        prompt = await u.effective_message.reply_text(
            PROMPT+'\n'+question+'\nردّ على هذه الرسالة خلال ٥ دقائق. للإلغاء /cancel',
            reply_markup=ForceReply(selective=True), protect_content=True)
        self.pending[uid] = (route, prompt.message_id, time.monotonic()+INPUT_TTL, self.store.rev)

    async def propose(self, u, uid, scope, summary, event, *, audience=(), message='', **changes):
        self.require_owner_chat(u,uid)
        if scope not in self.allowed(uid):
            raise Invalid('ما عندك صلاحية.')
        token = secrets.token_urlsafe(10)
        self.drafts[uid] = Draft(token, self.store.rev, time.monotonic()+DRAFT_TTL, scope,
                                 summary, dict(event=event, **changes), audience, message)
        await self.tell(u, 'مراجعة قبل التنفيذ\n\n'+summary+'\n\nصالح لمرّة وحدة خلال ٣ دقائق.',
                        [[b('✅ تأكيد الإرسال' if message else '✅ تأكيد', 'ok:'+token),
                          b('إلغاء', scope)]], back=None)

    async def confirm(self, u, c, uid, token):
        self.require_owner_chat(u,uid)
        d = self.drafts.get(uid)
        if not d or not secrets.compare_digest(d.token, token):
            raise Invalid('انتهت الموافقة أو استُخدمت.')
        self.drafts.pop(uid, None)
        if d.expires < time.monotonic() or d.scope not in self.allowed(uid) or d.rev != self.store.rev:
            raise Invalid('تغيّر الإعداد أو انتهت المهلة. راجع التعديل مرة ثانية.')
        if d.message:
            if self.sending or uid != self.owner or d.audience != self.store.recipients():
                raise Invalid('راجع المستلمين مرة ثانية.')
        new = d.change.get('new')
        if new and new['gate'] and d.scope == 'gate':
            for ch in new['channels']:
                await self.check_channel(c.bot, ch)
        self.store.change(uid, d.rev, **d.change)
        if d.message:
            stop = asyncio.Event()
            self.sending = stop
            self.outcome = 'جاري الإرسال للمشتركين.'
            c.application.create_task(self.broadcast(c.bot, d, stop))
            await self.menu(u,c,uid,'cast')
        else:
            await self.tell(u, '✅ تم الحفظ\n'+d.summary, [[b('فتح القسم', d.scope)]])

    async def check_channel(self, bot, ch):
        try:
            link = ch['join_url']
            private_url = link.startswith(('https://t.me/+','https://t.me/joinchat/'))
            got = await validate_channel(bot, ch['id'], ch['label'], link if private_url else None)
            if asdict(got) != ch:
                raise Invalid('تغيّر رابط القناة. أعد إضافتها.')
        except (ChannelCheck, TelegramError):
            raise Invalid('تعذّر التأكد من القناة. تأكد إن البوت مشرف بيها.')

    async def broadcast(self, bot, draft, stop):
        sent = skipped = errors = 0
        try:
            for uid in draft.audience:
                if stop.is_set() or self.cfg['maintenance']:
                    break
                x = self.store.user(uid)
                if x['banned'] or not x['optin']:
                    skipped += 1
                    continue
                rev = self.store.rev
                state, _ = await self.gate(bot, uid)
                if (state != 'allowed' or stop.is_set() or rev != self.store.rev
                        or not self.store.user(uid)['optin']):
                    skipped += 1
                    continue
                try:
                    await bot.send_message(uid, draft.message+'\n\nلإيقاف الإعلانات /unsubscribe',
                                           disable_web_page_preview=True)
                    sent += 1
                except TelegramError:
                    errors += 1
                await asyncio.sleep(0.12)
        finally:
            left = len(draft.audience)-sent-skipped-errors
            self.outcome = f'تم تسليم {sent}، تخطي {skipped}، تعذّر {errors}، متبقّي {left}.'
            self.sending = None
            self.store.log(self.owner, 'إذاعة · '+self.outcome)

    def buttons(self, cfg, key):
        return next((item for item in cfg['buttons'] if item['id'] == key), None)

    def member(self, raw):
        if re.fullmatch(r'\d{1,16}', raw) and valid_id(int(raw)):
            return int(raw)
        if re.fullmatch(r'@[a-zA-Z0-9_]{1,32}', raw):
            who = self.store.db.execute('SELECT uid FROM person WHERE username=?',(raw[1:].lower(),)).fetchone()
            if who:
                return who[0]
        raise Invalid('اكتب رقم الحساب أو اسم مستخدم مسجّل يبدأ بـ @.')

    def lookup(self, vid):
        v = next((v for v in self.catalogue() if v['id'] == vid), None)
        if not v or vid.startswith('clone:') or not re.fullmatch('[a-zA-Z0-9_-]{1,36}', vid):
            raise Invalid('اختار صوت من الفهرس العام.')
        return v

    def key_preview(self, cfg):
        return '\n'.join('  •  '.join(r) for r in pairs([v['label'] for v in cfg['buttons'] if v['show']])) or 'القائمة فارغة'

    async def clone_grant(self,u,uid,raw):
        """Grant or revoke voice cloning by @username, even before that account has ever written."""
        text=(raw or '').strip(); db=self.store; name=None; target=None
        if re.fullmatch(r'[1-9][0-9]{0,15}', text): target=int(text)
        else:
            name=text.lstrip('@').lower()
            if not re.fullmatch(r'[a-zA-Z0-9_]{1,32}', name): raise Invalid('اكتب @يوزر صحيح أو رقم حساب.')
            row=db.db.execute('SELECT uid FROM person WHERE username=?',(name,)).fetchone()
            target=row[0] if row else None
        if target:
            if target==self.owner: raise Invalid('حساب المالك مفعّل دائماً.')
            state=not db.user(target).get('clone')
            db.change(uid, db.rev, ('تفعيل' if state else 'إلغاء')+' نسخ الأصوات للحساب '+str(target), target=target, field='clone', value=state)
            return await self.tell(u,('تم تفعيل' if state else 'تم إلغاء')+' نسخ الأصوات للحساب '+str(target)+'.',[],'users')
        on = name not in db.pending_clones()
        db.clone_pending(name, on)
        db.log(uid, ('تفعيل' if on else 'إلغاء')+' نسخ الأصوات باليوزر @'+name)
        return await self.tell(u,('تم. أول ما يراسل البوت @'+name+' يتفعّل له نسخ الأصوات تلقائياً.') if on
                                else ('تم إلغاء التفعيل المعلّق لـ @'+name+'.'),[],'users')

    async def input(self, u, c, uid, raw):
        self.require_owner_chat(u,uid)
        current = self.pending.get(uid)
        reply = u.message.reply_to_message
        if not current or current[2] < time.monotonic() or current[3] != self.store.rev:
            self.pending.pop(uid, None)
            raise Invalid('انتهت مهلة الإدخال. افتح القسم مرة ثانية.')
        if not raw:
            raise Invalid('اكتب القيمة، أو اضغط /cancel.')
        if reply is not None and reply.message_id != current[1]:
            raise Invalid('اضغط رد على رسالة الإدخال نفسها، أو اضغط /cancel.')
        self.pending.pop(uid, None)
        scope, action, *extra = current[0].split(':')
        if scope not in self.allowed(uid):
            raise Invalid('انتهت الصلاحية.')
        cfg = deepcopy(self.cfg)
        if scope == 'users':
            if action == 'cloneuser':
                return await self.clone_grant(u,uid,raw)
            return await self.menu(u,c,uid, 'users:id:'+str(self.member(raw)))
        if scope == 'prefs':
            if action == 'welcome':
                if len(raw)>1000:
                    raise Invalid('الترحيب بحد أقصى ١٠٠٠ حرف.')
                cfg['welcome'] = raw
                event, summary = 'تعديل الترحيب', 'رسالة البدء الجديدة\n'+raw
            elif action == 'quota':
                cfg['quota'] = numeric(raw,10000)
                event, summary = 'الحصة اليومية', 'طلبات الصوت اليومية للحساب العادي · '+str(cfg['quota'] or 'بدون حد')
            else:
                cfg['text_max'] = numeric(raw,500,1)
                event, summary = 'حد النص', f'حد النص للصوت للطلب الواحد · {cfg["text_max"]} حرف'
        elif scope == 'gate':
            if len(cfg['channels']) >= 10:
                raise Invalid('الحد ١٠ قنوات.')
            parts = [v.strip() for v in raw.split('|')]
            selector = parts[0]
            if selector.startswith('https://t.me/') and len(selector.split('/')) == 4:
                selector = '@' + selector.split('/')[-1]
            if re.fullmatch(r'-\d{1,16}',selector):
                selector = int(selector)
            title = label(parts[1] if len(parts)>1 else 'انضم للقناة')
            invite = parts[2] if len(parts)==3 else None
            if len(parts)>3:
                raise Invalid('راجع صيغة القناة والرابط.')
            try:
                ch = await validate_channel(c.bot,selector,title,invite)
            except (ChannelCheck, TelegramError):
                raise Invalid('تأكد من المعرّف وأن البوت مشرف بالقناة. القناة الخاصة تحتاج رابط دعوة.')
            if any(x['id']==ch.id for x in cfg['channels']):
                raise Invalid('هاي القناة مضافة من قبل.')
            cfg['channels'].append(asdict(ch))
            event = 'إضافة قناة'
            summary = f'إضافة {title} · {ch.id}\n{ch.join_url}\nالاشتراك الإجباري {switch(cfg["gate"])}.'
            if invite:
                summary += '\nتأكد بنفسك أن رابط الدعوة يخص نفس القناة قبل التأكيد.'
        elif scope == 'keys' and action == 'vname':
            cfg['voice_keys'] = self.voice_layout(cfg)
            item = next((d for d in cfg['voice_keys'] if d['id']==extra[0]),None)
            if not item:
                raise Invalid('زر قديم.')
            name = label(raw)
            if any(d['label']==name and d!=item for d in cfg['voice_keys']):
                raise Invalid('الاسم مستخدم.')
            event, summary = 'تسمية زر صوت', item['label']+' ← '+name
            item['label'] = name
        elif scope == 'keys':
            if action in ('add','edit'):
                parts = [v.strip() for v in raw.split('|',1)]
                if len(parts)!=2 or not 1 <= len(parts[1]) <= 1200:
                    raise Invalid('اكتب الاسم ثم | ثم الرد من ١ إلى ١٢٠٠ حرف.')
                name, body = label(parts[0]), parts[1]
                if action == 'add':
                    if len(cfg['buttons'])>=18:
                        raise Invalid('الحد ١٨ زر.')
                    key = 'x'+secrets.token_hex(4)
                    cfg['buttons'].append(dict(id=key, label=name, reply=body, show=True))
                    event = 'إضافة زر'
                else:
                    key = extra[0]
                    item = self.buttons(cfg,key)
                    if not item or 'reply' not in item:
                        raise Invalid('اختار زر رد مخصص.')
                    item.update(label=name,reply=body)
                    event = 'تعديل زر وردّه'
                summary = event+' · '+name+'\n'+body
            else:
                key, name = extra[0], label(raw)
                item = self.buttons(cfg,key)
                if not item:
                    raise Invalid('الزر ما موجود.')
                event, summary = 'تسمية زر', item['label']+' ← '+name
                item['label'] = name
            if (any(item['id']!=key and item['label']==name for item in cfg['buttons'])
                    or any(name==v and k!=key for k,v in self.labels.items())):
                raise Invalid('الاسم مستخدم. اختار اسم ثاني.')
            old = self.buttons(self.cfg,key)
            if old and old['label']!=name:
                cfg['retired'] = (cfg['retired']+[old['label']])[-80:]
            summary += '\n\nشكل القائمة بعد التغيير\n'+self.key_preview(cfg)
        elif scope == 'voice':
            if action == 'find':
                self.searches[uid] = label(raw,64).casefold()
                return await self.menu(u,c,uid, 'voice:page:0')
            vid = extra[0]
            voice = self.lookup(vid)
            newname = label(raw,40)
            cfg['voices'].setdefault(vid,{})['name'] = newname
            event, summary = 'تسمية صوت', self.named(vid,voice['t'])+' ← '+newname
        elif scope == 'cast':
            if len(raw)>2500:
                raise Invalid('الرسالة بحد أقصى ٢٥٠٠ حرف.')
            audience = self.store.recipients()
            if not audience or self.sending or cfg['maintenance']:
                raise Invalid('ماكو مستلمين متاحين حالياً أو توجد إذاعة جارية.')
            return await self.propose(u,uid,scope,f'إرسال بحد أقصى إلى {len(audience)} مشترك\n\n'+raw+
                '\n\nلإيقاف الإعلانات /unsubscribe','بدء إذاعة', audience=audience, message=raw)
        else:
            raise Invalid('افتح القسم من جديد.')
        await self.propose(u,uid,scope,summary,event,new=cfg)

    def statistics(self):
        s=self.metrics.snapshot(self.owner,self.count_saved()); r=s['receipts']
        rows=['📊 إحصائيات رصد',f'محادثات خاصة محفوظة · {s["saved_private"]}',
              f'قياس من {stamp(s["start"])} بغداد. الفترات: ٢٤ ساعة / ٧ أيام / ٣٠ يوم.']
        for label,column in [('نشاط خاص',2),('أول ظهور مسجّل',3),('محادثات استلمت صوت',4)]:
            vals=' / '.join(str(w[column])+(' (جزئي)' if w[1] else '') for w in s['windows'])
            rows.append(f'{label} · {vals}')
        rows.append(f'المسجّل حتى ٣٢ يوم: {r["received"]} ناجح، {r["failed"]} فشل، {r["uncertain"]} غير مؤكد، {r["prepared"]} معلّق.')
        rows.append(f'محظورون الآن: {s["bans"]}، VIP: {s["vip"]}.')
        public_names={v['id']:v['t'] for v in self.catalogue()}
        for key,num in s['ranked']:
            if key in public_names and not self.hidden(key):rows.append(f'صوت عام: {public_names[key][:40]} · {num}')
        clones=sum(n for route,state,n in s['routes'] if route=='clone_complete' and state=='returned')
        rows.append(f'إكمال الاستنساخ المسجّل للأيام الظاهرة: {clones}.')
        if s['coverage']=='recorded_only':rows.append('تنبيه: التغطية ناقصة أو يوجد طلب غير محسوم. العدّ للمسجّل فقط.')
        rows.append('تفاعل قبل تحقق الاشتراك يدخل بالنشاط، مو ضمن الاستلام. المعاينة وطلبات المجموعات خارج أرقام الوصول الخاص.')
        return '\n'.join(rows)

    async def menu(self, u, c, uid, route):
        self.require_owner_chat(u,uid)
        parts = route.split(':')
        section = parts[0]
        action = parts[1] if len(parts)>1 else ''
        arg = parts[2] if len(parts)>2 else ''
        rights = self.allowed(uid)
        cfg = deepcopy(self.cfg)
        db = self.store
        if route == 'home':
            options = [b(SECTIONS[k], k) for k in rights]
            intro = ('👋 هلا بيك بلوحة رصد\n\n'
                     f'الاشتراك الإجباري {switch(cfg["gate"])}  •  الصيانة {"مفعّلة" if cfg["maintenance"] else "متوقفة"}\n'
                     f'المحادثات الخاصة المحفوظة · {self.count_saved()}\n\nاختار القسم اللي تريد تتحكّم بيه.')
            return await self.tell(u,intro,pairs(options),None)
        if section == 'ok':
            return await self.confirm(u,c,uid,action)
        if section not in rights:
            raise Invalid('هذا القسم للمالك فقط.')
        title = SECTIONS[section]
        async def page(text, rows, back='home'):
            await self.tell(u,title+'\n\n'+text,rows,back)
        async def ask(question):
            await self.ask(u,uid,route,question)
        async def edit(summary,event):
            await self.propose(u,uid,section,summary,event,new=cfg)

        if section == 'stats':
            if action=='csv':
                snapshot=self.metrics.snapshot(uid,self.count_saved())
                await u.effective_message.reply_document(
                    document=io.BytesIO(csv_snapshot(snapshot).encode('utf-8-sig')),filename='rasd-stats.csv',
                    caption='إحصائيات مجمّعة بدون أسماء أو أرقام حسابات.',protect_content=True)
                db.log(uid,'تصدير أرقام مجمّعة')
                return
            return await self.tell(u,self.statistics(),[[b('تحديث','stats'),b('تنزيل CSV','stats:csv')]])

        if section == 'users':
            if action=='find':
                return await ask('اكتب رقم حساب المستخدم أو @username من اللي تفاعلوا ويّا البوت.')
            if action in ('','recent','bans','vip'):
                condition = {'bans':'banned=1','vip':'vip=1'}.get(action,'last_at IS NOT NULL')
                offset = numeric(arg or '0',10000000)
                result = db.db.execute(f'SELECT uid,username FROM person WHERE {condition} ORDER BY last_at DESC,uid LIMIT 7 OFFSET ?', (offset,)).fetchall()
                cards = [[b('🔎 بحث بالحساب','users:find')],
                         [b('المحظورون','users:bans'),b('⭐ VIP','users:vip'),b('الأحدث','users:recent')]]
                for r in result[:6]:
                    name = ('@'+r['username']+' · ') if r['username'] else ''
                    cards.append([b(name+str(r['uid']),'users:id:'+str(r['uid']))])
                nav = []
                which = 'users:'+(action or 'recent')+':'
                if offset: nav.append(b('السابق',which+str(max(offset-6,0))))
                if len(result)>6: nav.append(b('التالي',which+str(offset+6)))
                if nav: cards.append(nav)
                return await page('اختار حساب أو ابحث بالرقم.' if result else 'ماكو نتائج بهالقائمة بعد.',cards)
            target = self.member(arg)
            x = db.user(target)
            if action == 'id':
                rows = []
                if target != self.owner:
                    rows.append([b('فك الحظر' if x['banned'] else '🚫 حظر','users:banned:'+arg)])
                    rows.append([b('إلغاء نسخ الأصوات' if x.get('clone') else '🎙 تفعيل نسخ الأصوات','users:cloneflag:'+arg)])
                if uid==self.owner and target!=uid:
                    rows.append([b('إلغاء VIP' if x['vip'] else '⭐ منح VIP','users:vipflag:'+arg),
                                 b('إلغاء الإعفاء' if x['exempt'] else 'إعفاء من الاشتراك','users:exempt:'+arg)])
                name = '@'+x['username'] if x['username'] else 'ماكو اسم مستخدم محفوظ'
                last = stamp(x['last_at']) if x['last_at'] else 'غير مسجّل'
                return await page(f'{name}\nرقم الحساب · {target}\nآخر تفاعل · {last}\nالحظر {switch(x["banned"])}\nVIP {switch(x["vip"])}\nإعفاء الاشتراك {switch(x["exempt"])}\nنسخ الأصوات {switch(x.get("clone"))}\nطلبات الصوت المسلّمة اليوم · {db.served(target)}\n\nتأكد من رقم الحساب قبل تعديل الصلاحيات.', rows,'users')
            field = {'banned':'banned','vipflag':'vip','exempt':'exempt','cloneflag':'clone'}[action]
            if target == self.owner:
                raise Invalid('هذا الحساب أو الإجراء محمي.')
            name = {'banned':'الحظر','vip':'VIP','exempt':'إعفاء الاشتراك','clone':'نسخ الأصوات'}[field]
            change = ('إلغاء ' if x[field] else 'تفعيل ')+name
            return await self.propose(u,uid,section,change+f' للحساب {target}',change,
                                      target=target,field=field,value=not x[field])

        if section == 'gate':
            if action=='add':
                return await ask('للقناة العامة اكتب @channel أو @channel | اسم الزر\nللقناة الخاصة اكتب رقمها السالب | اسم الزر | رابط الدعوة الخاص\nلازم البوت يكون مشرف بالقناة.')
            if action in ('toggle','vip'):
                key = 'gate' if action=='toggle' else 'vip_free'
                if key=='gate' and not cfg['channels']:
                    raise Invalid('أضف قناة وتأكد منها أولاً.')
                cfg[key] = not cfg[key]
                name = 'الاشتراك الإجباري' if key=='gate' else 'إعفاء VIP من الاشتراك'
                event = ('تفعيل ' if cfg[key] else 'إيقاف ')+name
                return await edit(event+f'\nعدد القنوات · {len(cfg["channels"])}',event)
            if action=='remove':
                ch = next((x for x in cfg['channels'] if str(x['id'])==arg),None)
                if not ch:
                    raise Invalid('القناة غير موجودة.')
                cfg['channels'].remove(ch)
                if not cfg['channels']: cfg['gate']=False
                return await edit(f'إزالة {ch["label"]} {arg} من شرط الدخول فقط.\nالاشتراك بعد التعديل {switch(cfg["gate"])}.','إزالة شرط قناة')
            rows = [[b('➕ إضافة قناة','gate:add'), b('إيقاف الشرط' if cfg['gate'] else 'تفعيل الشرط','gate:toggle')],
                    [b('إعفاء VIP · '+switch(cfg['vip_free']),'gate:vip')]]
            for ch in cfg['channels']:
                rows.append([b('إزالة · '+ch['label']+' '+str(ch['id']),'gate:remove:'+str(ch['id']))])
            return await page(f'الشرط {switch(cfg["gate"])} · {len(cfg["channels"])} قناة\nالمستخدم يحتاج يشترك بكل القنوات المضافة. تگدر تعفي حساب من قسم المستخدمين.',rows)

        if section=='voice':
            if action=='find':
                return await ask('اكتب اسم الصوت العام أو جزء منه أو معرّفه.')
            if action in ('','page','hidden'):
                if not action: self.searches.pop(uid,None)
                if action=='hidden': self.searches[uid] = None
                query = self.searches.get(uid,'')
                page_index = numeric(arg or '0',100000)
                hits = [v for v in self.catalogue() if
                    (self.hidden(v['id']) if query is None else
                     query in (v['id']+' '+v['t']+' '+self.named(v['id'],'')).casefold())]
                rows = [[b('🔎 بحث','voice:find'),b('المخفية','voice:hidden'),b('الكل','voice')]]
                for v in hits[page_index*6:page_index*6+6]:
                    vid = v['id']
                    mark = '🙈 ' if self.hidden(vid) else ('📌 ' if cfg['voices'].get(vid,{}).get('top') else '')
                    rows.append([b(mark+self.named(vid,v['t'])[:38]+' · '+vid[:5],'voice:id:'+vid)])
                nav=[]
                if page_index: nav.append(b('السابق','voice:page:'+str(page_index-1)))
                if len(hits)>(page_index+1)*6: nav.append(b('التالي','voice:page:'+str(page_index+1)))
                if nav: rows.append(nav)
                return await page(f'الفهرس العام · {len(hits)} نتيجة\nالتعديلات تخص العرض فقط. العينات الخاصة ما تظهر هنا.',rows)
            v = self.lookup(arg)
            name = self.named(arg,v['t'])
            meta = cfg['voices'].setdefault(arg,{})
            if action=='id':
                return await page(name+'\n'+arg+'\nتعديل العرض يحافظ على الملف الأصلي.',
                    [[b('تغيير الاسم','voice:rename:'+arg),b('إظهار' if meta.get('hidden') else 'إخفاء','voice:hide:'+arg)],
                     [b('إلغاء التثبيت' if meta.get('top') else 'تثبيت بأول القائمة','voice:top:'+arg)],
                     [b('استرجاع العرض الأصلي','voice:reset:'+arg)]],'voice')
            if action=='rename':
                return await ask('اكتب الاسم الجديد للصوت '+name+' بحد ٤٠ حرف.')
            if action=='reset':
                cfg['voices'].pop(arg,None)
                event = 'استرجاع العرض الأصلي'
            else:
                key = {'hide':'hidden','top':'top'}[action]
                meta[key] = not meta.get(key)
                event = ('إخفاء الصوت' if meta[key] else 'إظهار الصوت') if key=='hidden' else ('تثبيت الصوت' if meta[key] else 'فك التثبيت')
            return await edit(event+' · '+name+'\n'+arg,event)

        if section=='keys' and action.startswith('v'):
            cfg['voice_keys'] = entries = self.voice_layout(cfg)
            if action=='vlist':
                pos = numeric(arg or '0',1000)
                rows=[[b(('🟢 ' if item['show'] else '⚪ ')+item['label'],'keys:vid:'+item['id'])]
                      for item in entries[pos:pos+8]]
                nav=[]
                if pos: nav.append(b('السابق','keys:vlist:'+str(max(0,pos-8))))
                if len(entries)>pos+8: nav.append(b('التالي','keys:vlist:'+str(pos+8)))
                if nav: rows.append(nav)
                return await page('قائمة تحويل النص إلى كلام · '+str(len(entries))+' زر\nالإخفاء يغيّر القائمة ويحافظ على الأوامر.',rows,'keys')
            item = next((d for d in entries if d['id']==arg),None)
            if not item: raise Invalid('اختار زر من قائمة الصوت.')
            index=entries.index(item)
            if action=='vid':
                rows = [[b('تغيير الاسم','keys:vname:'+arg),b('إخفاء' if item['show'] else 'إظهار','keys:vshow:'+arg)]]
                nav=[]
                if index: nav.append(b('⬆️ تقديم','keys:vup:'+arg))
                if index+1<len(entries): nav.append(b('⬇️ تأخير','keys:vdown:'+arg))
                if nav: rows.append(nav)
                return await page('زر الصوت · '+item['label'],rows,'keys:vlist:'+str(index//8*8))
            if action=='vname':
                return await ask('اكتب الاسم الجديد لزر '+item['label'])
            if action=='vshow':
                item['show']=not item['show']
                event='إظهار زر صوت' if item['show'] else 'إخفاء زر صوت'
            elif action in ('vup','vdown'):
                pos = index + (1 if action=='vdown' else -1)
                if not 0<=pos<len(entries): raise Invalid('هذا آخر مكان متاح.')
                entries[index],entries[pos]=entries[pos],entries[index]
                event='ترتيب زر صوت'
            else:
                raise Invalid('زر غير متاح.')
            return await edit(event+' · '+item['label']+'\n\n'+'  •  '.join(r['label'] for r in entries if r['show']),event)

        if section=='keys':
            if action=='add':
                return await ask('اكتب اسم الزر ثم | ثم الرد النصي، مثلاً\nالتواصل | راسلنا بالخاص')
            if not action:
                rows = [[b('➕ زر رد جديد','keys:add'), b('👁 معاينة','keys:preview')], [b('🎙 أزرار قائمة الأصوات','keys:vlist')]]
                for item in cfg['buttons']:
                    rows.append([b(('🟢 ' if item['show'] else '⚪ ')+item['label'],'keys:id:'+item['id'])])
                return await page('اختار زر حتى تغيّر اسمه، ترتيبه أو ظهوره. يتحدّث كيبورد المستخدم عند /start.',rows)
            if action=='preview':
                return await page('المعاينة للمستخدم\n\n'+self.key_preview(cfg),[],'keys')
            item = self.buttons(cfg,arg)
            if item is None:
                raise Invalid('هذا الزر ما موجود.')
            buttons = cfg['buttons']
            index = buttons.index(item)
            name = item['label']
            if action=='id':
                rows=[[b('تغيير الاسم','keys:rename:'+arg),
                       b('إخفاء' if item['show'] else 'إظهار','keys:show:'+arg)]]
                nav=[]
                if index: nav.append(b('⬆️ تقديم','keys:up:'+arg))
                if index+1<len(buttons): nav.append(b('⬇️ تأخير','keys:down:'+arg))
                if nav: rows.append(nav)
                if 'reply' in item:
                    rows.append([b('تعديل الرد','keys:edit:'+arg),b('حذف الزر','keys:remove:'+arg)])
                details = item.get('reply') or 'زر أصلي. إخفاؤه يبقي الأمر البرمجي متاحاً.'
                return await page(name+'\n\n'+details,rows,'keys')
            if action=='rename':
                return await ask('اكتب الاسم الجديد للزر '+name+' بحد ٣٢ حرف.')
            if action=='edit':
                return await ask('اكتب الاسم والرد الجديد بالشكل التالي\nاسم الزر | الرد')
            if action=='show':
                item['show']=not item['show']
                event='إظهار زر' if item['show'] else 'إخفاء زر'
            elif action in ('up','down'):
                pos = index + (1 if action=='down' else -1)
                if not 0<=pos<len(buttons): raise Invalid('هذا آخر مكان متاح.')
                buttons[index],buttons[pos] = buttons[pos],buttons[index]
                event='ترتيب زر'
            elif action=='remove' and 'reply' in item:
                buttons.remove(item)
                cfg['retired']=(cfg['retired']+[name])[-80:]
                event='حذف زر مخصص'
            else:
                raise Invalid('العملية غير متاحة.')
            return await edit(event+' · '+name+'\n\nالشكل بعد التعديل\n'+self.key_preview(cfg),event)

        if section=='cast':
            if action=='write':
                if not db.recipients() or self.sending or cfg['maintenance']:
                    raise Invalid('ماكو مستلمين متاحين أو أكو إرسال جاري أو صيانة.')
                return await ask('اكتب نص الإذاعة للمشتركين، لحد ٢٥٠٠ حرف. تشوف المعاينة قبل الإرسال.')
            if action=='stop' and self.sending:
                self.sending.set()
                db.log(uid,'طلب إيقاف إذاعة')
                self.outcome = 'جاري إيقاف الإرسال. الرسالة اللي وصلت تبقى عند المستلم.'
            rows = [[b('إيقاف الباقي','cast:stop')]] if self.sending else [[b('✍️ كتابة ومعاينة','cast:write')]]
            rows.append([b('تحديث','cast')])
            return await page(f'عدد المشتركين المتاحين · {len(db.recipients())}\nالاشتراك الطوعي عبر /subscribe والإلغاء عبر /unsubscribe. تعاد مراجعة أهلية المستلم قبل التسليم.\n\n'+self.outcome,rows)

        if section=='prefs':
            questions = {'welcome':'اكتب رسالة الترحيب، بحد ١٠٠٠ حرف.',
                         'max':'اكتب حد نص طلب الصوت من ١ إلى ٥٠٠ حرف.',
                         'quota':'كم طلب صوت مسلّم لكل مستخدم عادي باليوم؟ اكتب ٠ لإلغاء الحد أو من ١ إلى ١٠٠٠٠. VIP معفي.'}
            if action in questions:
                return await ask(questions[action])
            if action=='maintenance':
                cfg['maintenance']=not cfg['maintenance']
                event=('تشغيل' if cfg['maintenance'] else 'إنهاء')+' الصيانة'
                return await edit(event+'\nيقتصر الوضع على الطلبات الجديدة. الإدارة تبقى متاحة بالخاص.',event)
            return await page('الترحيب\n'+cfg['welcome']+f'\n\nحد النص · {cfg["text_max"]} حرف\nطلبات الصوت اليومية · {cfg["quota"] or "بدون حد"}\nالصيانة · {switch(cfg["maintenance"])}',
                [[b('رسالة الترحيب','prefs:welcome'),b('حد النص','prefs:max')],
                 [b('الحد اليومي','prefs:quota'),b('إنهاء الصيانة' if cfg['maintenance'] else 'بدء الصيانة','prefs:maintenance')]])

        if section=='staff':
            if action in ('','page'):
                offset = numeric(arg or '0',10000000)
                legacy = db.legacy_roles(uid,offset)
                known = {'stats':'إحصائيات سابقاً','moderate':'إشراف سابقاً'}
                rows = [[b(str(r['uid'])+' · '+known.get(r['role'],'دور قديم'),'staff:clear:'+str(r['uid']))]
                        for r in legacy[:8]]
                nav = []
                if offset:
                    nav.append(b('السابق','staff:page:'+str(max(0,offset-8))))
                if len(legacy)>8:
                    nav.append(b('التالي','staff:page:'+str(offset+8)))
                if nav:
                    rows.append(nav)
                return await page('الأدوار القديمة ما تفتح اللوحة. تگدر تلغي الدور بس؛ حسابه وبياناته تبقى.', rows)
            if action!='clear':
                raise Invalid('تفويض الإدارة غير متاح. اللوحة للمالك فقط.')
            target = self.member(arg)
            if target == self.owner or not db.user(target)['role']:
                raise Invalid('ماكو دور قديم قابل للإلغاء.')
            return await self.propose(u,uid,section,f'إزالة الدور القديم للحساب {target} فقط. تبقى بياناته.',
                                      'إزالة دور قديم',target=target,field='role',value='')

        if section=='lock':
            if action=='reset':
                self.pending.clear()
                self.drafts.clear()
                self.searches.clear()
                db.log(uid,'إلغاء كل المسودات')
            return await page(f'المالك · {self.owner}\nالوصول من الخاص فقط. كل تعديل يتطلب موافقة جديدة خلال ٣ دقائق.\nإدخالات معلّقة · {len(self.pending)}\nموافقات معلّقة · {len(self.drafts)}',
                [[b('إلغاء كل المسودات المعلّقة','lock:reset')],[b('مراجعة المشرفين','staff')]])

        if section=='backup':
            if action=='save':
                return await self.propose(u,uid,section,'حفظ نقطة استرجاع بقاعدة اللوحة بدل النقطة اليدوية السابقة، للإعدادات الظاهرة فقط.','حفظ نقطة إعدادات',save=True)
            if action in ('checkpoint','previous'):
                event='استعادة نقطة الإعدادات' if action=='checkpoint' else 'تراجع عن آخر تعديل للعرض'
                restored = db.recover(action)
                # A client may still display its old reply keyboard after a rollback.
                names = {x['label'] for x in restored['buttons']}
                omitted = [x['label'] for x in cfg['buttons'] if x['label'] not in names]
                restored['retired'] = list(dict.fromkeys(restored['retired']+cfg['retired']+omitted))[-80:]
                return await self.propose(u,uid,section,event+'\nيشمل الترحيب والحدود والأزرار وعرض الأصوات العامة.\n'+self.key_preview(restored),event,new=restored)
            control = db.control()
            when = stamp(control['captured']) if control['captured'] else 'بعد ما انحفظت'
            rows=[[b('حفظ نقطة الآن','backup:save')],[b('حالة تخزين العينات','health')]]
            if control['checkpoint']: rows.append([b('استرجاع النقطة','backup:checkpoint')])
            if control['previous']: rows.append([b('تراجع عن آخر تعديل','backup:previous')])
            return await page('نقطة استرجاع بقاعدة اللوحة · '+when+'\n\nتخص الترحيب والأزرار والحدود وعرض الأصوات. ما تشمل التسجيلات أو حسابات المستخدمين أو صلاحياتهم أو القنوات. تضيع إذا ضاعت قاعدة اللوحة.',rows)

        if section=='health':
            rss = 'غير متاح'
            try:
                status = Path('/proc/self/status').read_text()
                rss = '%.1f MiB' % (int(re.search(r'VmRSS:\s+([0-9]+)',status)[1])/1024)
            except (OSError,TypeError,ValueError):
                pass
            mins = int(time.monotonic()-self.started)//60
            storage = shutil.disk_usage(Path.cwd() if db.is_pg else db.path.parent)
            backend = "PostgreSQL" if db.is_pg else "SQLite"
            database = 'متصلة' if db.scalar('SELECT 1')==1 else 'تعذّر الاتصال'
            vault=getattr(self,'sample_vault',None)
            samples='التخزين المشفّر للعينات غير مهيأ بهالنسخة.'
            if db.is_pg and vault is not None and vault.store is db:
                # Owner dashboard only. Aggregate metadata, no keys, samples, paths, or decryption.
                n,used=db.db.execute('SELECT count(*),coalesce(sum(bytes),0) FROM private_sample').fetchone()
                cap=vault.limit
                size=f'{cap//1048576} MiB' if cap%1048576==0 else f'{cap} بايت'
                samples=(f'العينات المشفّرة · {n}\nحجمها · {int(used):,} بايت من حد التطبيق {size}\n'
                         'العدد يخص قاعدة الاختبار وحدها. ما يثبت وجود نسخة احتياطية أو اكتمال الأصوات الأصلية.')
            return await page(f'منذ تحميل اللوحة · {mins//60} ساعة و{mins%60} دقيقة\nذاكرة عملية رصد · {rss}\nالمتاح على قرص التطبيق · {storage.free//1048576} MiB\nقاعدة اللوحة · {backend} · {database}\n\n{samples}\n\nقياسات محلية. حصة الاستضافة وفاتورتها ما تنقري هنا.',[[b('تحديث القياسات','health')]])

        if section=='audit':
            offset=numeric(action or '0',10000000)
            rows = db.db.execute('SELECT * FROM audit ORDER BY seq DESC LIMIT 11 OFFSET ?', (offset,)).fetchall()
            detail = [f'{stamp(r["ts"])} · {r["actor"]}\n{r["event"]}'+(f' · {r["target"]}' if r['target'] else '') for r in rows[:10]]
            nav = [b('الأحدث','audit')]
            if len(rows)>10: nav.append(b('الأقدم','audit:'+str(offset+10)))
            return await page(('\n\n'.join(detail) if detail else 'ماكو عمليات بعد.')+'\n\nبتوقيت بغداد. مدة حفظ السجل ٩٠ يوم.',[nav])
        raise Invalid('حدّث القائمة.')
