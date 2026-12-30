"""Offline integration slice: private admin, owner-enabled membership and maintenance.
Ordinary v85 behavior is preserved when controls are off. Do not deploy this review.
"""
import asyncio
from copy import deepcopy
import logging
import os
import re
import time
from telegram import Update, InlineKeyboardButton as Key, InlineKeyboardMarkup as Grid, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import TypeHandler, ApplicationHandlerStop
from rasd_admin import Admin, Invalid, PREFIX, PROMPT, SECTIONS, VERIFY, b, pairs, private
from rasd_state import valid_id, now

CMD={'start','imagine','forget','status','tasks','export','project','voice','say','endtts'}
LEGACY_CB=('m:','v:','p:','u:','t:')
# A button that is off turns off its whole function: its keyboard entry, its label, every command
# and callback under it, and the plain-text route into it. It is not only a display toggle.
GATED=('tts','model','mode')
OFF={'tts':'🔊 تحويل النص لكلام متوقّف حالياً من لوحة الإدارة.',
     'model':'🤖 الذكاء الاصطناعي متوقّف حالياً من لوحة الإدارة.',
     'mode':'⚡ تغيير الوضع متوقّف حالياً من لوحة الإدارة.'}
PREF_ROUTES={'prefs:maintenance','prefs:welcome','prefs:max','prefs:quota'}

class FirstControlSlice(Admin):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        try:
            self.store.db.execute('CREATE TABLE IF NOT EXISTS rasd_notice_consent (uid BIGINT PRIMARY KEY)')
        except BaseException:
            self.store.db.close(); raise
        # Reuse owner draft preview and one-use confirm; roster is intentionally separate from activity.
        self.store.recipients=self.notice_audience

    def notice_audience(self):
        if not self.cfg.get('broadcast_enabled',False): return ()
        if not self.cfg.get('moderation_enabled',False):
            sql='SELECT uid FROM rasd_notice_consent ORDER BY uid'
        else:
            sql=('SELECT q.uid FROM rasd_notice_consent q LEFT JOIN person p ON q.uid=p.uid '
                 'WHERE coalesce(p.banned,0)=0 ORDER BY q.uid')
        return tuple(r[0] for r in self.store.db.execute(sql))

    def consent(self,uid,enabled):
        if not valid_id(uid): raise Invalid('رقم الحساب مو صالح.')
        if enabled:
            self.store.db.execute('INSERT INTO rasd_notice_consent(uid) VALUES(?) ON CONFLICT(uid) DO NOTHING',(uid,))
        else:
            self.store.db.execute('DELETE FROM rasd_notice_consent WHERE uid=?',(uid,))

    async def broadcast(self,bot,draft,stop):
        sent=skipped=errors=0
        try:
            for uid in draft.audience:
                if stop.is_set() or self.cfg['maintenance'] or not self.cfg.get('broadcast_enabled'):
                    break
                def allowed_now():
                    return bool(self.store.scalar('SELECT count(*) FROM rasd_notice_consent WHERE uid=?',(uid,)) and
                                (not self.cfg.get('moderation_enabled') or not self.store.user(uid)['banned']))
                if not allowed_now(): skipped+=1; continue
                rev=self.store.rev
                state,_=await self.gate(bot,uid)
                if rev!=self.store.rev or state!='allowed' or stop.is_set() or not allowed_now(): skipped+=1; continue
                try:
                    await bot.send_message(uid,draft.message+'\n\nلإيقاف الإعلانات /unsubscribe',disable_web_page_preview=True)
                    sent+=1
                except TelegramError:
                    errors+=1
                await asyncio.sleep(0.12)
        finally:
            left=len(draft.audience)-sent-skipped-errors
            self.outcome=f'تم تسليم {sent}، تخطّي {skipped}، تعذّر {errors}، متبقّي {left}. ما راح يُعاد الإرسال تلقائياً.'
            self.sending=None
            self.store.log(self.owner,'إذاعة · '+self.outcome)

    async def roster_page(self,u,parts):
        per=10
        total=self.store.scalar('SELECT count(*) FROM person')
        live=self.store.scalar('SELECT count(*) FROM person WHERE first_at IS NOT NULL')
        pages=max(1,(total+per-1)//per)
        page=int(parts[2]) if len(parts)>2 and parts[2].isdigit() else 0
        page=max(0,min(page,pages-1))
        rows=self.store.db.execute('SELECT uid,username,first_at,last_at FROM person ORDER BY coalesce(last_at,0) DESC, uid LIMIT 10 OFFSET ?',(page*per,)).fetchall()
        lines=['المستخدمون · %d مسجل · %d معروف نشاطهم بعد التثبيت' % (total,live),'صفحة %d من %d' % (page+1,pages)]
        for r in rows:
            when=r['last_at'] or r['first_at']
            stamp=time.strftime('%Y-%m-%d',time.localtime(when)) if when else 'قديم'
            lines.append('%s · %s · %s' % (r['uid'],('@'+r['username']) if r['username'] else 'بلا اسم',stamp))
        nav=[]
        if page>0: nav.append(b('السابق','users:page:'+str(page-1)))
        if page+1<pages: nav.append(b('التالي','users:page:'+str(page+1)))
        return await self.tell(u,'\n'.join(lines),[nav] if nav else [])

    async def menu(self,u,c,uid,route):
        self.require_owner_chat(u,uid)
        scope=route.split(':',1)[0]
        if route=='home':
            rows=pairs([b(name,key) for key,name in SECTIONS.items()])
            return await self.tell(u,'إدارة رصد بالخاص · نسخة مراجعة معزولة\n\n'
                                   'اشتراك وصيانة وحظر وترحيب اختياري. كلها مطفّية بالبداية. بقية الأقسام تبين حدودها مؤقتاً.',rows,None)
        if scope in ('gate','ok','audit','backup','staff','lock') or route=='health':
            return await super().menu(u,c,uid,route)
        if scope=='users':
            parts=route.split(':'); action=(parts+[''])[1]
            if action=='toggle':
                cfg=deepcopy(self.cfg); cfg['moderation_enabled']=not cfg.get('moderation_enabled',False)
                event='تفعيل الحظر' if cfg['moderation_enabled'] else 'إيقاف الحظر'
                return await self.propose(u,uid,'users',event+' للحسابات المحددة فقط.',event,new=cfg)
            if not action:
                live=self.cfg.get('moderation_enabled',False)
                total=self.store.scalar('SELECT count(*) FROM person')
                return await self.tell(u,'حظر الحسابات · '+('فعّال' if live else 'مطفّي')+
                                       '\nالمسجلين · %d' % total+
                                       '\nكل من وصل البوت يتسجل تلقائياً، والقديمين انسجلوا من ذاكرة البوت.',
                                       [[b('قائمة المستخدمين','users:page:0')],
                                        [b('🎙 نسخ الأصوات بيوزر','users:cloneuser')],
                                        [b('البحث بالرقم','users:find'),b('الحسابات المحظورة','users:bans')],
                                        [b('تغيير حالة الحظر','users:toggle')]])
            if action=='page': return await self.roster_page(u,parts)
            if action=='cloneuser':
                pending=self.store.pending_clones()
                tail=('\nمعلّق بيوزر · '+', '.join('@'+x for x in pending[:6])) if pending else ''
                return await self.ask(u,uid,route,'اكتب @يوزر الشخص اللي تريد تفعّل له نسخ الأصوات، حتى لو ما استخدم البوت قبل. نفس الخطوة تلغي التفعيل.'+tail)
            if action=='find': return await self.ask(u,uid,route,'اكتب رقم حساب تليگرام اللي تريد تراجعه.')
            if action=='id':
                target=self.member(parts[2]); item=self.store.user(target)
                if target==self.owner: return await self.tell(u,'حساب المالك ما ينحظر.')
                return await self.tell(u,'الحساب · '+str(target)+'\nالحظر '+('مسجل' if item['banned'] else 'مو مسجل'),
                                       [[b('تعديل الحظر','users:banned:'+str(target))], [b('تبديل VIP للاشتراك','users:vipflag:'+str(target)),b('تبديل إعفاء الاشتراك','users:exempt:'+str(target))]])
            if action=='bans':
                rows=self.store.db.execute('SELECT uid FROM person WHERE banned=1 ORDER BY uid LIMIT 10').fetchall()
                return await self.tell(u,'الحظر المسجّل · أول ١٠ حسابات',[[b(str(r['uid']),'users:id:'+str(r['uid']))] for r in rows])
            if action in ('vipflag','exempt','cloneflag'): return await super().menu(u,c,uid,route)
            if action!='banned' or not self.cfg.get('moderation_enabled'): raise Invalid('فعّل الحظر أولاً أو ارجع للقسم.')
            return await super().menu(u,c,uid,route)
        if route=='prefs:max_legacy':
            cfg=deepcopy(self.cfg); cfg['text_limit_enabled']=False
            return await self.propose(u,uid,'prefs','الرجوع لحد النص الموجود في v85.','ترجيع حد النص',new=cfg)
        if route=='prefs:welcome_legacy':
            cfg=deepcopy(self.cfg); cfg.pop('welcome_override',None)
            return await self.propose(u,uid,'prefs','ترجيع ترحيب v85 الأصلي.','ترجيع الترحيب',new=cfg)
        if route=='prefs':
            return await self.tell(u,'الصيانة · '+('تشتغل' if self.cfg['maintenance'] else 'مطفّية')+
                                   '\nترحيب خاص · '+('فعّال' if self.cfg.get('welcome_override') else 'مطفّي'),
                                   [[b('غيّر حالة الصيانة','prefs:maintenance')],
                                    [b('تغيير الترحيب','prefs:welcome'),b('الترحيب الأصلي','prefs:welcome_legacy')],
                                    [b('حد النص بالخاص','prefs:max'),b('حد v85','prefs:max_legacy')],
                                    [b('طلبات الصوت باليوم في الخاص','prefs:quota')]])
        if route in PREF_ROUTES:
            return await super().menu(u,c,uid,route)
        if route in ('stats:scope','cast:scope'):
            key='activity_enabled' if scope=='stats' else 'broadcast_enabled'
            cfg=deepcopy(self.cfg); cfg[key]=not cfg.get(key,False)
            if scope=='cast' and cfg[key]: cfg['broadcast_ever_enabled']=True
            event=('تفعيل' if cfg[key] else 'إيقاف')+(' عدّ الطلبات بدون هويات' if scope=='stats' else ' خيار الاشتراك بالإذاعات')
            return await self.propose(u,uid,scope,event,event,new=cfg)
        if route=='stats':
            recent=self.store.scalar("SELECT coalesce(sum(n),0) FROM telemetry_event WHERE route='other' AND outcome='entered' AND day>=?",(now()//86400-6,))
            total=self.store.scalar('SELECT count(*) FROM person')
            live=self.store.scalar('SELECT count(*) FROM person WHERE first_at IS NOT NULL')
            return await self.tell(u,f'المسجلين باللوحة · {total}\n'
                                   f'منهم معروف نشاطهم بعد التثبيت · {live}\n'
                                   f'محادثات خاصة موجودة بالذاكرة · {self.count_saved()}\n'
                                   f'طلبات مرصودة بلا هوية في آخر سبعة أيام تقويمية UTC · {recent}\n'
                                   'المسجلين القدامى أرقامهم من ذاكرة البوت وتواريخهم غير معروفة، والعدّ يبدي من التفعيل.',
                                   [[b('قائمة المستخدمين','users:page:0')],[b('تغيير تفعيل العدّ','stats:scope')]])
        if route=='cast':
            ready=self.cfg.get('broadcast_enabled',False)
            rows=[[b('تغيير التفعيل','cast:scope')]]
            if ready:
                rows += [[b('إيقاف الباقي','cast:stop')]] if self.sending else [[b('كتابة ومعاينة','cast:write')]]
            roster=self.store.scalar('SELECT count(*) FROM person WHERE banned=0')
            return await self.tell(u,'الإذاعة النصية · '+('فعّالة' if ready else 'مطفّية')+
                                   f'\nالمشتركين المتاحين · {len(self.store.recipients())}'
                                   f'\nكل المسجلين · {roster}'
                                   '\nالإرسال للذين اشتركوا فقط. الباقي يبينون بالقائمة بدون إرسال.\n'+self.outcome,rows)
        if scope=='cast':
            if not self.cfg.get('broadcast_enabled'): raise Invalid('خيار الاشتراك بالإذاعة مطفّي.')
            return await super().menu(u,c,uid,route)
        if route=='voice':
            return await self.tell(u,f'سجلات فهرس الأصوات العام المحلي · {len(self.catalogue())}\n'
                                   'التحكم يغيّر عرض الأصوات العامة فقط. ما يحذف ملفات أو يغيّر الصوت المختار مسبقاً.',
                                   [[b('معاينة وتعديل الفهرس','voice:page:0'), b('تغيير تفعيل العرض','voice:scope')]])
        if route in ('keys:scope','voice:scope'):
            k='menus_enabled' if scope=='keys' else 'voices_enabled'
            cfg=deepcopy(self.cfg); cfg[k]=not cfg.get(k,False)
            event=('تفعيل' if cfg[k] else 'إيقاف')+(' عرض الأزرار الخاص' if scope=='keys' else ' عرض الأصوات الخاص')
            return await self.propose(u,uid,scope,event,event,new=cfg)
        if scope=='voice': return await super().menu(u,c,uid,route)
        if route=='keys':
            rows=[[b('تغيير التفعيل','keys:scope'),b('زر رد جديد','keys:add'),b('معاينة','keys:preview')]]
            rows += [[b(x['label'],'keys:id:'+x['id'])] for x in self.cfg['buttons']]
            return await self.tell(u,'عرض الأزرار الخاص · '+('فعّال' if self.cfg.get('menus_enabled') else 'مطفّي')+
                                   '\nالأوامر القديمة نفسها تبقى متوفرة.',rows)
        if scope=='keys':
            if route.split(':')[1].startswith('v'): raise Invalid('أزرار قائمة الأصوات تبقى مثل الأصل في هاي النسخة.')
            return await super().menu(u,c,uid,route)
        if route in SECTIONS:
            return await self.tell(u,SECTIONS[route]+'\nماكو تعديل متاح لهذا القسم في نسخة المراجعة الحالية.')
        raise Invalid('هذا الإجراء غير متاح.')

    async def propose(self,u,uid,scope,summary,event,**changes):
        cfg=changes.get('new')
        if cfg and scope=='prefs' and event=='تعديل الترحيب': cfg['welcome_override']=True
        if cfg and scope=='prefs' and event=='حد النص': cfg['text_limit_enabled']=True
        return await super().propose(u,uid,scope,summary,event,**changes)

class ScopedLayer:
    def __init__(self,owner,board,legacy_keyboard,route=None,voice=None):
        self.owner,self.board,self.legacy_keyboard=owner,board,legacy_keyboard
        self.route=route; self.voice=voice; self._tts_received=set(); self._tracked={}

    def track(self,uid,name):
        """Every real account that reaches the bot is registered, not only private-chat traffic."""
        board=self.board
        if not board or not valid_id(uid): return
        t=now(); last=self._tracked.get(uid)
        if last is not None and t-last<300: return
        if len(self._tracked)>4000: self._tracked.clear()
        self._tracked[uid]=t
        if time.time() < getattr(self,'_roster_skip',0): return   # the database was unreachable a moment ago
        t0=time.time()
        try:
            board.store.seen(uid,name)
            dt=time.time()-t0
            if dt>0.3: logging.info('ROSTER slow %.2fs',dt)
        except Exception as e:
            self._roster_skip=time.time()+120   # one failed attempt per two minutes, never one per message
            logging.warning('Rasd roster unavailable (%s)',type(e).__name__)

    def backfill(self,uids):
        """One-time: register the ids the bot already remembers. Unknown dates stay unknown."""
        board=self.board
        if not board: return 0
        try:
            if board.store.scalar('SELECT count(*) FROM person')>=5: return 0
            added=board.store.register_many(uids)
            if added: logging.info('Rasd roster backfilled %d remembered ids',added)
            return added
        except Exception as e:
            logging.warning('Rasd roster backfill unavailable (%s)',type(e).__name__); return 0

    def clone_allowed(self,uid,username=None):
        """Voice cloning is owner-only unless the owner enabled it for that account or its username."""
        board=self.board
        if not board: return True
        if uid==self.owner: return True
        try:
            if board.store.user(uid).get('clone'): return True
            return bool(username and board.store.claim_pending_clone(uid,username))
        except Exception: return False

    def clone_save(self,vid,data=None,txt=None):
        """Keep the sample in the panel database so a deploy cannot delete it."""
        board=self.board
        if not board or not vid: return False
        try:
            board.store.db.execute('CREATE TABLE IF NOT EXISTS rasd_clone_sample (vid TEXT PRIMARY KEY, data BYTEA, txt TEXT)')
            board.store.db.execute('INSERT INTO rasd_clone_sample(vid,data,txt) VALUES(?,?,?) ON CONFLICT(vid) DO UPDATE SET data=coalesce(excluded.data,rasd_clone_sample.data), txt=coalesce(excluded.txt,rasd_clone_sample.txt)',(vid,data,txt))
            return True
        except Exception as e:
            logging.warning('Rasd clone store unavailable (%s)',type(e).__name__); return False

    def clone_load(self,vid):
        board=self.board
        if not board or not vid: return (None,None)
        try:
            row=board.store.db.execute('SELECT data,txt FROM rasd_clone_sample WHERE vid=?',(vid,)).fetchone()
            if not row: return (None,None)
            data=row['data']
            return (bytes(data) if data is not None else None, row['txt'])
        except Exception: return (None,None)

    def voice_save(self,uid,on,vid=None,title=None):
        """Voice mode lives in the panel database so a restart cannot drop it."""
        board=self.board
        if not board or not valid_id(uid): return False
        try:
            board.store.db.execute('CREATE TABLE IF NOT EXISTS rasd_voice_mode (uid TEXT PRIMARY KEY, on_flag INTEGER, vid TEXT, title TEXT)')
            board.store.db.execute('INSERT INTO rasd_voice_mode(uid,on_flag,vid,title) VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET on_flag=excluded.on_flag, vid=excluded.vid, title=excluded.title',(str(uid),1 if on else 0,vid,title))
            return True
        except Exception as e:
            logging.warning('Rasd voice state unavailable (%s)',type(e).__name__); return False

    def voice_all(self):
        board=self.board
        if not board: return {}
        try:
            return {r['uid']:{'on':bool(r['on_flag']),'vid':r['vid'],'title':r['title']} for r in board.store.db.execute('SELECT uid,on_flag,vid,title FROM rasd_voice_mode')}
        except Exception: return {}

    def clone_has(self,vids):
        """Which of these cloned voices still have their sample in the panel database."""
        board=self.board
        vids=[v for v in (vids or ()) if v]
        if not board or not vids: return set()
        try:
            q=','.join('?'*len(vids))
            return {r['vid'] for r in board.store.db.execute('SELECT vid FROM rasd_clone_sample WHERE vid IN (%s)'%q,tuple(vids))}
        except Exception: return set()

    def clone_drop(self,vid):
        board=self.board
        if not board or not vid: return False
        try:
            board.store.db.execute('DELETE FROM rasd_clone_sample WHERE vid=?',(vid,)); return True
        except Exception: return False

    def recovered(self,key):
        """True once a one-time recovery has run, so it never repeats."""
        board=self.board
        if not board: return True
        try:
            board.store.db.execute('CREATE TABLE IF NOT EXISTS rasd_recovery (key TEXT PRIMARY KEY)')
            return board.store.db.execute('SELECT 1 FROM rasd_recovery WHERE key=?',(key,)).fetchone() is not None
        except Exception as e:
            logging.warning('Rasd recovery marker unavailable (%s)',type(e).__name__); return True

    def recover(self,uids,key):
        """Add recovered ids as legacy rows (unknown dates) and remember that it is done."""
        board=self.board
        if not board: return 0
        try:
            board.store.db.execute('CREATE TABLE IF NOT EXISTS rasd_recovery (key TEXT PRIMARY KEY)')
            added=board.store.register_many(uids)
            board.store.db.execute('INSERT INTO rasd_recovery(key) VALUES(?) ON CONFLICT(key) DO NOTHING',(key,))
            return added
        except Exception as e:
            logging.warning('Rasd recovery unavailable (%s)',type(e).__name__); return 0

    def allows(self,key):
        """True unless the panel is managing the keyboard and that button is switched off."""
        board=self.board
        if not board: return True
        cfg=board.cfg
        if not cfg.get('menus_enabled'): return True
        item=next((x for x in cfg.get('buttons',()) if x.get('id')==key),None)
        return bool(item and item.get('show'))

    def disabled(self,u,cmd,data,raw,cfg):
        """Refusal text when this update belongs to a feature whose button is off, else None."""
        if not cfg.get('menus_enabled'): return None
        message=getattr(u,'message',None); key=None
        if data:
            if data.startswith('m:'): key='model'
            elif data.startswith(('v:','p:','u:','t:')): key='tts'
        elif cmd in ('say','voice','endtts'): key='tts'
        elif cmd=='imagine': key='model'
        elif cmd: key=None
        elif getattr(message,'photo',None): key='model'
        elif getattr(message,'voice',None) or getattr(message,'audio',None): key='tts'
        elif raw:
            key=next((k for k,v in self.board.labels.items() if raw==v),None)
            if key is None:
                if any(x.get('label')==raw for x in cfg.get('buttons',())) or raw in cfg.get('retired',()): return None
                try: key=self.route(u.effective_chat.id) if self.route else 'model'
                except Exception: key='model'
        if key not in GATED or self.allows(key): return None
        self._off_key = key
        return OFF.get(key)

    async def handle(self,u,c):
        t0=time.time()
        try: return await self._handle(u,c)
        finally:
            dt=time.time()-t0
            if dt>0.3: logging.info("GATE slow %.2fs", dt)

    async def _handle(self,u,c):
        p=u.effective_user; q=u.callback_query; msg=u.effective_message
        raw=((u.message.text or '').strip() if u.message else '')
        if p and not p.is_bot: self.track(p.id,getattr(p,'username',None))
        words=raw.split(); cmd=words[0][1:].split('@')[0].casefold() if raw.startswith('/') else ''
        data=getattr(q,'data',None); data=data if isinstance(data,str) else ''
        original=u.message.reply_to_message if u.message else None
        board=self.board
        owner=bool(private(u) and p.id==self.owner)
        form=bool(original and isinstance(original.text,str) and original.text.startswith(PROMPT)
                  and original.from_user and original.from_user.id==c.bot.id and owner and board and p.id in board.pending)
        cancel=bool(cmd=='cancel' and owner and board and (p.id in board.pending or p.id in board.drafts))
        pending=bool(owner and board and not cmd and raw and p.id in board.pending)
        admin=cmd=='admin' or cmd.startswith('admin_') or data.startswith((PREFIX,'ca:')) or form or cancel or pending
        if admin:
            try:
                if not owner:
                    if q: await q.answer('الدخول للمالك بالخاص فقط.', show_alert=True)
                    elif private(u): await msg.reply_text('الدخول للمالك بالخاص فقط.')
                elif board is None:
                    if q: await q.answer('قاعدة اللوحة غير متاحة.',show_alert=True)
                    else: await msg.reply_text('قاعدة اللوحة غير متاحة.')
                elif cmd.startswith('admin_') or data.startswith('ca:'):
                    if q: await q.answer('زر قديم.',show_alert=True)
                    else: await msg.reply_text('هذا المدخل القديم غير متاح.')
                else:
                    async with board.ui_lock:
                        board.require_owner_chat(u,p.id)
                        state=board.store.control()
                        if not state or (state['owner'],state['rev']) != (p.id,board.store.rev):
                            raise RuntimeError('Admin snapshot is not authoritative')
                        if q: await q.answer()
                        if (form or pending) and not cancel:
                            pending=board.pending[p.id][0]
                            allowed=pending in ('gate:add','users:find','users:cloneuser','prefs:welcome','prefs:max','prefs:quota','voice:find','cast:write') or pending.startswith(('voice:rename:','keys:rename:','keys:add','keys:edit:'))
                            if not allowed: raise Invalid('الإجراء مو متاح.')
                            await board.input(u,c,p.id,raw)
                        else:
                            route=data[len(PREFIX):] if q else 'home'
                            board.pending.pop(p.id,None)
                            if not route.startswith('ok:'): board.drafts.pop(p.id,None)
                            await board.menu(u,c,p.id,route)
            except Invalid as e:
                if owner: await msg.reply_text(str(e),protect_content=True)
            except Exception as e:
                logging.warning('Rasd admin scope unavailable (%s)',type(e).__name__)
                if owner and msg: await msg.reply_text('تعذّر فتح لوحة الإدارة.',protect_content=True)
            raise ApplicationHandlerStop
        if not p or not msg or not (u.message or q) or p.is_bot: return
        if cmd in ('subscribe','unsubscribe') and private(u) and board:
            active=board.cfg.get('broadcast_enabled',False)
            if active or (cmd=='unsubscribe' and board.cfg.get('broadcast_ever_enabled',False)):
                try:
                    board.consent(p.id,cmd=='subscribe')
                    await msg.reply_text('اشتركت بإذاعات رصد. تگدر تلغي عبر /unsubscribe.' if cmd=='subscribe' else 'تم إلغاء اشتراك الإذاعة.')
                except Exception as e:
                    logging.warning('Rasd notice consent unavailable (%s)',type(e).__name__)
                    await msg.reply_text('تعذّر حفظ اختيار الإذاعة.')
                raise ApplicationHandlerStop
        relevant=(data==VERIFY or data.startswith(LEGACY_CB)) if q else (
            cmd in CMD or (not cmd and bool(u.message.text or u.message.photo or u.message.voice or u.message.audio)))
        if not relevant: return
        if board is None:
            # Full mode cannot infer that an unavailable persistent policy was disabled before the crash.
            if q: await q.answer('السياسة غير متاحة مؤقتاً.',show_alert=True)
            elif private(u): await msg.reply_text('رصد ما يگدر يتأكد من السياسة حالياً.')
            raise ApplicationHandlerStop
        cfg=board.cfg
        if cfg.get('activity_enabled',False) and data!=VERIFY:
            board.note('other','entered')  # Named counter only. No chat, user, text or reply content.
        off=self.disabled(u,cmd,data,raw,cfg); key_off_is_model=(off is not None and getattr(self,'_off_key',None)=='model')
        gate,maintenance=cfg['gate'],cfg['maintenance']
        moderation=cfg.get('moderation_enabled',False)
        menu=bool(cfg.get('menus_enabled') and (cmd=='start' or (not q and not cmd and raw)))
        voice=bool(cfg.get('voices_enabled') and data.startswith(('v:','p:','u:')) and not data[2:].startswith('clone:'))
        welcome=(cmd=='start' and cfg.get('welcome_override',False))
        if not (gate or maintenance or moderation or welcome or menu or voice or off):
            if data==VERIFY: await q.answer('شرط الاشتراك مطفّي. أعد طلبك.'); raise ApplicationHandlerStop
            return  # untouched Update; no user tracking, no receipt, database or provider call
        if maintenance and not owner:
            await board.notice(u,'رصد بالصيانة حالياً.'); raise ApplicationHandlerStop
        if moderation and p.id!=self.owner:
            try:
                blocked=bool(board.store.user(p.id)['banned'])
            except Exception:
                await board.notice(u,'تعذّر تأكيد صلاحية استخدام رصد.'); raise ApplicationHandlerStop
            if blocked:
                await board.notice(u,'استخدام رصد متوقّف لهذا الحساب.'); raise ApplicationHandlerStop
        if gate:
            rev=board.store.rev
            try:
                state,need=await board.gate(c.bot,p.id)
            except Exception:
                state,need='unavailable',[]
            if board.store.rev != rev: state,need='unavailable',[]
            if state!='allowed':
                if q:
                    await q.answer('بعدك تحتاج تشترك.' if need else 'تعذّر تأكيد الاشتراك.',show_alert=True)
                elif private(u):
                    keys=[[Key(x.label,url=x.join_url)] for x in need]
                    keys.append([Key('تحقّق من الاشتراك',callback_data=VERIFY)])
                    await msg.reply_text('اشترك بالقنوات التالية.' if need else 'تعذّر تأكيد الاشتراك.',reply_markup=Grid(keys))
                raise ApplicationHandlerStop
        if data==VERIFY:
            await q.answer('تم التحقق. أعد طلبك الأصلي.' if gate else 'شرط الاشتراك مطفّي.')
            raise ApplicationHandlerStop
        if off:
            # Owner and members alike: an off button is off.
            plain=bool(msg and not q and not cmd and raw)
            hint=bool(private(u) and owner and re.fullmatch(r'@[A-Za-z0-9_]{3,32}', raw or ''))
            if plain and key_off_is_model and not hint:
                # Plain text with the AI button off: speak it when voice mode is on, otherwise say nothing at all.
                try:
                    if self.voice: await self.voice(u,c)
                except Exception as e: logging.warning('Rasd voice fallback unavailable (%s)',type(e).__name__)
                raise ApplicationHandlerStop
            if hint:
                # A bare username from the owner is usually a panel input whose prompt was lost or expired.
                off=('لتفعيل نسخ الأصوات لهذا اليوزر: /admin ← المستخدمون ← «🎙 نسخ الأصوات بيوزر»، '
                     'وبعدها اكتب اليوزر مباشرة خلال ٥ دقائق.')
            if q: await q.answer(off,show_alert=True)
            elif private(u) and msg: await msg.reply_text(off,protect_content=True)
            raise ApplicationHandlerStop
        if voice and board.hidden(data[2:]):
            await q.answer('هذا الصوت العام مخفي من القائمة.',show_alert=True)
            raise ApplicationHandlerStop
        if welcome or (menu and cmd=='start'):
            await msg.reply_text(cfg['welcome'] if welcome else 'أهلاً 👋 اختر من الأزرار:',
                                 reply_markup=self.keyboard(self.legacy_keyboard()))
            raise ApplicationHandlerStop
        if menu and not q and not cmd:
            visible=board.resolve(raw)
            if visible and 'reply' in visible:
                await msg.reply_text(visible['reply'],disable_web_page_preview=True)
                raise ApplicationHandlerStop
            known=raw in cfg['retired'] or any(x['label']==raw for x in cfg['buttons']) or raw in board.labels.values()
            if not visible and known:
                await msg.reply_text('تغيّرت الأزرار. افتح /start لتحديثها.')
                raise ApplicationHandlerStop

    def tts_limit(self,u,original):
        if not self.board or not self.board.cfg.get('text_limit_enabled',False) or not private(u): return original
        return min(original,self.board.cfg['text_max'])

    def tts_reserve(self,u):
        board=self.board
        if not board or not board.cfg['quota'] or not private(u): return None,None
        uid=u.effective_user.id; mid=u.effective_message.message_id; key=(uid,mid,uid)
        try:
            if key in board.inflight: return None,'الطلب دا ينفذ.'
            if uid!=self.owner and not board.store.user(uid)['vip']:
                busy=sum(x[2]==uid and x not in self._tts_received for x in board.inflight)
                if board.store.served(uid)+busy>=board.cfg['quota']:
                    return None,'وصلت حد طلبات الصوت لليوم بتوقيت بغداد.'
            if not board.metrics.prepare(uid,mid): return None,'هذا الطلب مسجّل، ما نعيده تلقائياً.'
            board.inflight.add(key)
            return key,None
        except Exception as e:
            logging.warning('Rasd quota unavailable (%s)',type(e).__name__)
            return None,'تعذّر التأكد من حد الصوت.'

    def tts_record(self,key):
        if self.board and key:
            try:
                if self.board.metrics.settled(key[0],key[1],'received',uid=key[2]): self._tts_received.add(key)
            except Exception as e:
                self.board.metrics.local_uncertain=True
                logging.warning('Rasd TTS receipt uncertain (%s)',type(e).__name__)

    def tts_finish(self,key,attempted):
        if self.board and key:
            try:
                if key not in self._tts_received:
                    self.board.metrics.settled(key[0],key[1],'uncertain' if attempted else 'failed',uid=key[2])
            except Exception:
                self.board.metrics.local_uncertain=True
            finally:
                self.board.inflight.discard(key); self._tts_received.discard(key)

    def keyboard(self,legacy):
        if not self.board or not self.board.cfg.get('menus_enabled'): return legacy
        rows=pairs([x['label'] for x in self.board.cfg['buttons'] if x['show']])
        return ReplyKeyboardMarkup(rows,resize_keyboard=True,is_persistent=True) if rows else ReplyKeyboardRemove()

    def canonical(self,text):
        if not self.board or not self.board.cfg.get('menus_enabled'): return text
        return self.board.canonical(text)

    def public_projection(self,rows):
        if not self.board or not self.board.cfg.get('voices_enabled'): return rows
        # Clone records never enter the public catalogue adapter and are never modified or filtered.
        return self.board.project(rows)

    def display_meta(self,v):
        if not self.board or not self.board.cfg.get('voices_enabled') or str(v.get('id','')).startswith('clone:'): return v
        return dict(v,t=self.board.named(v['id'],v['t']))

def install_scoped(app, *, labels, catalogue, saved, legacy_keyboard, factory=FirstControlSlice.configured, route=None, roster=None, voice=None):
    if os.environ.get('RASD_ADMIN_SCOPED_OFFLINE') != '1': return None
    raw=os.environ.get('RASD_OWNER_ID','')
    oid=int(raw) if re.fullmatch(r'[1-9][0-9]{0,15}',raw) else None
    board=None
    if not valid_id(oid) or os.environ.get('RASD_ADMIN_STORAGE')!='postgres':
        logging.warning('Rasd scoped-mode policy lacks verified configuration')
    else:
        try:
            board=factory(labels,catalogue,saved)
        except Exception as e:
            logging.warning('Rasd full-mode policy unavailable (%s)',type(e).__name__)
    layer=ScopedLayer(oid,board,legacy_keyboard,route,voice)
    if board is not None and roster is not None:
        try: layer.backfill(roster())
        except Exception as e: logging.warning('Rasd roster unavailable (%s)',type(e).__name__)
    app.add_handler(TypeHandler(Update,layer.handle,block=True),group=-100)
    return layer
