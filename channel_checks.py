"""Read-only membership adapter. Never changes Telegram or publishes a gate."""
from dataclasses import dataclass
import asyncio
import re

@dataclass(frozen=True)
class Channel:
    id: int
    label: str
    join_url: str

class ChannelCheck(ValueError): pass
OPTIONS=dict(read_timeout=5,connect_timeout=5,pool_timeout=5)

async def validate_channel(bot, selector, button, invite=None):
    if not isinstance(button,str) or not 1<=len(button.strip())<=32:raise ChannelCheck('Invalid button label')
    if type(selector) is not int and not (isinstance(selector,str) and re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{4,31}',selector)):raise ChannelCheck('Invalid channel reference')
    if type(selector) is int and selector>=0:raise ChannelCheck('Invalid chat ID')
    chat=await bot.get_chat(selector,**OPTIONS)
    if chat.type not in {'channel','group','supergroup'} or type(chat.id) is not int or chat.id>=0:raise ChannelCheck('Not a channel or group')
    username=getattr(chat,'username',None)
    if isinstance(selector,str) and (not username or '@'+username.casefold()!=selector.casefold()):raise ChannelCheck('Wrong channel')
    if type(selector) is int and chat.id!=selector:raise ChannelCheck('Wrong chat ID')
    perm=await bot.get_chat_member(chat.id,bot.id,**OPTIONS)
    if perm.status not in {'administrator','creator'}:raise ChannelCheck('Bot must be an administrator')
    if username:
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}',username):raise ChannelCheck('Invalid public username')
        if invite:raise ChannelCheck('Public channel uses its canonical public link')
        url='https://t.me/'+username
    else:
        if not isinstance(invite,str) or not re.fullmatch(r'https://t\.me/(?:\+|joinchat/)[A-Za-z0-9_-]{8,100}',invite):raise ChannelCheck('Without a usable invite the private destination cannot be published')
        # No API-side invite creation or disclosure in this candidate; link identity must be confirmed independently.
        url=invite
    return Channel(chat.id,button.strip(),url)

async def eligibility(bot,uid,channels,*,enabled,owner_id,explicit_exempt=(),vip_exempt=False,is_vip=False):
    if type(uid) is not int or uid<=0:return 'invalid',()
    if not enabled or uid==owner_id or uid in explicit_exempt or (vip_exempt and is_vip):return 'allowed',()
    ids=tuple(dict.fromkeys(c.id for c in channels))
    if not ids or len(ids)>10:return 'unavailable',()
    async def check(cid):
        try:
            m=await bot.get_chat_member(cid,uid,**OPTIONS)
            if m.status=='restricted':return bool(m.is_member)
            if m.status in {'member','administrator','creator'}:return True
            if m.status in {'left','kicked'}:return False
            return None
        except Exception:return None
    checks=await asyncio.gather(*(check(cid) for cid in ids))
    if None in checks:return 'unavailable',()
    missing=tuple(cid for cid,member in zip(ids,checks) if not member)
    return ('missing' if missing else 'allowed'),missing
