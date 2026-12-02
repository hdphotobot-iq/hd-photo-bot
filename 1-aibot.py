import urllib.error, re
import os, io, json, logging, asyncio, urllib.request, urllib.parse, random
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, ContextTypes, filters
logging.basicConfig(level=logging.INFO)
TOKEN = os.environ["AI_BOT_TOKEN"]
KEY = os.environ.get("POLLINATIONS_KEY", "").strip()
TXT = "https://gen.pollinations.ai/v1/chat/completions" if KEY else "https://text.pollinations.ai/openai"
IMG = "https://gen.pollinations.ai/image/" if KEY else "https://image.pollinations.ai/prompt/"
SYS = "You are a friendly helpful assistant. Reply in the same language and dialect as the user (Iraqi Arabic if they write Iraqi). Be clear and concise."
HIST = {}

import threading, time, re
_locks = {"txt": threading.Lock(), "img": threading.Lock()}
_last = {"txt": 0.0, "img": 0.0}
KIMI = os.environ.get("KIMI_MODEL", "moonshotai/kimi-k3.1-pro")
TXT_ANON = "https://text.pollinations.ai/openai"
IMG_ANON = "https://image.pollinations.ai/prompt/"
GAP = 1.0 if KEY else 46.0  # anonymous free tier: 1 request / 45 s / IP

def _call(kind, make_req, timeout, want_image=False, gap=None):
    gap = GAP if gap is None else gap
    """Serialize calls per kind and respect the free-tier limit; retry on 402/503."""
    last = None
    for attempt in range(4):
        with _locks[kind]:
            wait = _last[kind] + gap - time.time()
            if wait > 0: time.sleep(wait)
            try:
                with urllib.request.urlopen(make_req(), timeout=timeout) as r:
                    data = r.read()
                    ctype = r.headers.get("Content-Type") or ""
                _last[kind] = time.time()
                if want_image and "image" not in ctype: raise RuntimeError("not an image")
                return data
            except urllib.error.HTTPError as e:
                _last[kind] = time.time()
                body = e.read().decode("utf-8", "ignore")
                m = re.search(r"Retry after (\d+)s", body)
                logging.warning("%s HTTP %s retry-after=%s", kind, e.code, m.group(1) if m else "-")
                last = e
                if e.code not in (402, 429, 503): raise
                if m and e.code != 503: _last[kind] = time.time() + int(m.group(1)) - gap + 1
            except Exception as e:
                _last[kind] = time.time(); last = e; logging.warning("%s err %s", kind, e)
    raise last

def _post(messages, model="openai-fast", timeout=60, anon=False):
    use = KEY and not anon
    def mk():
        return urllib.request.Request(TXT_ANON if anon else TXT, data=json.dumps({"model": model, "messages": messages}).encode(),
                                      headers=dict({"Content-Type": "application/json", "User-Agent": "curl/8.5.0"}, **({"Authorization": "Bearer " + KEY} if use else {})))
    return json.loads(_call("txt", mk, timeout, gap=(46.0 if anon else None)))["choices"][0]["message"]["content"].strip()

def _img(prompt, anon=False):
    use = KEY and not anon
    def mk():
        url = (IMG_ANON if anon else IMG) + urllib.parse.quote(prompt) + "?width=1024&height=1024&nologo=true&seed=%d" % random.randint(1, 10**6)
        return urllib.request.Request(url, headers=dict({"User-Agent": "curl/8.5.0"}, **({"Authorization": "Bearer " + KEY} if use else {})))
    return _call("img", mk, 120, want_image=True, gap=(46.0 if anon else None))

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text("هلا! اني بوت ذكاء اصطناعي مجاني.\n"
                               "اكتب اي رسالة وراح اجاوبك.\n"
                               "لتوليد صورة: /imagine وصف الصورة\nمثال: /imagine قطة تلبس نظارة شمسية")

async def imagine(u: Update, c: ContextTypes.DEFAULT_TYPE):
    p = " ".join(c.args).strip()
    if not p:
        await u.message.reply_text("اكتب وصف الصورة بعد الامر، مثلا:\n/imagine منظر غروب على نهر دجلة"); return
    await c.bot.send_chat_action(u.effective_chat.id, "upload_photo")
    msg = await u.message.reply_text("جاري توليد الصورة... (قد تاخذ لين دقيقة، الخدمة المجانية تسمح بصورة كل 45 ثانية)")
    for attempt in range(2):
        try:
            data = await asyncio.to_thread(_img, p, attempt == 1)
            await u.message.reply_photo(io.BytesIO(data), caption=p[:200])
            logging.info("IMAGINE ok (%d bytes)", len(data))
            await msg.delete(); return
        except Exception as e:
            logging.warning("IMAGINE fail %s: %s", attempt, e)
    await msg.edit_text("تعذر توليد الصورة الان، جرب مرة ثانية بعد شوي.")

AR_VERB = r"(?:صمم|صممي|ارسم|ارسمي|ولد|ولّد|انشئ|أنشئ|اعمل|سوي|سوّي|اصنع|جهز|اريد|أريد|ابي|ابغى|ابغي|اعطني|أعطني|جيب|هات|عايز)"
AR_NOUN = r"(?:صورة|صوره|رسمة|رسمه|لوحة|لوحه|تصميم|شعار|لوغو|بوستر)"
EN_NOUN = r"(?:image|picture|photo|drawing|logo|illustration|portrait|poster|wallpaper)"

def wants_image(t):
    t = t.strip()
    if re.search(r"(?:^|\s)(?:ارسم|ارسمي|draw|paint)\b", t, re.I): return True
    if re.search(AR_VERB + r"\s*(?:لي|لى|ل)?\s*(?:\S+\s+){0,2}?" + AR_NOUN, t): return True
    if re.match(r"\s*" + AR_NOUN + r"\b", t) and len(t) > 12: return True
    if re.search(r"\b(?:generate|create|make|design|imagine|show)\b[^.?!]{0,20}\b" + EN_NOUN, t, re.I): return True
    return False

async def chat(u: Update, c: ContextTypes.DEFAULT_TYPE):
    t = (u.message.text or "").strip()
    if not t: return
    if wants_image(t):
        c.args = [t]
        return await imagine(u, c)
    cid = u.effective_chat.id
    h = HIST.setdefault(cid, [])
    h.append({"role": "user", "content": t})
    del h[:-8]
    await c.bot.send_chat_action(cid, "typing")
    try:
        msgs = [{"role": "system", "content": SYS}] + h
        ans = None
        if KEY:
            try:
                ans = await asyncio.to_thread(_post, msgs, KIMI, 90)
                logging.info("CHAT via %s", KIMI)
            except Exception as e:
                logging.warning("KIMI fail %s, falling back", e)
        if ans is None and KEY:
            try:
                ans = await asyncio.to_thread(_post, msgs)
                logging.info("CHAT via plain key model")
            except Exception as e:
                logging.warning("key plain fail %s, anonymous", e)
        if ans is None:
            ans = await asyncio.to_thread(_post, msgs, "openai-fast", 60, True)
            logging.info("CHAT via anonymous")
        h.append({"role": "assistant", "content": ans}); del h[:-8]
        for i in range(0, len(ans), 4000):
            await u.message.reply_text(ans[i:i + 4000])
        logging.info("CHAT ok")
    except Exception as e:
        logging.warning("CHAT fail %s", e)
        await u.message.reply_text("خدمة الذكاء الاصطناعي المجانية مضغوطة حاليا، ارسل رسالتك مرة ثانية بعد دقيقة.")

def main():
    app = ApplicationBuilder().token(TOKEN).build()
    async def on_err(u, c): logging.warning("handler error: %s", c.error)
    app.add_error_handler(on_err)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("imagine", imagine))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    logging.info("AIBOT starting")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
