import os, io, re, json, time, base64, random, logging, asyncio, threading, urllib.request, urllib.parse, urllib.error
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, ContextTypes, filters
logging.basicConfig(level=logging.INFO)
TOKEN = os.environ["AI_BOT_TOKEN"]
KEY = os.environ.get("POLLINATIONS_KEY", "").strip()
GEN_TXT = "https://gen.pollinations.ai/v1/chat/completions"
GEN_IMG = "https://gen.pollinations.ai/image/"
ANON_TXT = "https://text.pollinations.ai/openai"
ANON_IMG = "https://image.pollinations.ai/prompt/"
UA = {"User-Agent": "curl/8.5.0"}
# ordered chain, strongest first; every one is not paid-only on Pollinations
CHAIN = [m.strip() for m in os.environ.get("CHAT_CHAIN",
    "moonshotai/kimi-k3.1-pro,deepseek/deepseek-v4.1-flash,z-ai/glm-5.3,nvidia/nemotron-3-ultra,openai/gpt-oss-20b").split(",") if m.strip()]
IMG_CHAIN = [m.strip() for m in os.environ.get("IMG_CHAIN",
    "black-forest-labs/flux.1.1-pro,tongyi-mai/z-image-turbo").split(",") if m.strip()]
CHEAP = ["deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3", "openai/gpt-oss-20b"]
COOL = {}
def cool(m, secs): COOL[m] = time.time() + secs
def cooling(m): return COOL.get(m, 0) > time.time()
SYS = ("You are a friendly, smart assistant. Reply in the same language and dialect as the user (Iraqi Arabic if they write Iraqi). "
       "Be clear and concise. You remember the user across conversations: use the 'Known about the user' notes below when relevant.")
_lock_anon = threading.Lock(); _last_anon = [0.0]

# ---------- persistent memory ----------
DATA = os.environ.get("DATA_DIR", "./data"); os.makedirs(DATA, exist_ok=True)
MEMF = os.path.join(DATA, "mem.json")
GH_TOKEN = os.environ.get("GH_MEM_TOKEN", "").strip(); GH_REPO = os.environ.get("GH_MEM_REPO", "").strip()
MEM = {}; _dirty = [False]; _mlock = threading.Lock()

def _gh(method, path, body=None):
    req = urllib.request.Request("https://api.github.com/repos/%s/contents/%s" % (GH_REPO, path),
        data=json.dumps(body).encode() if body else None, method=method,
        headers={"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json", "User-Agent": "aibot"})
    with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read())

_sha = [None]
def mem_load():
    global MEM
    try:
        if GH_TOKEN and GH_REPO:
            r = _gh("GET", "mem.json"); _sha[0] = r["sha"]
            MEM = json.loads(base64.b64decode(r["content"]).decode()); logging.info("MEM loaded from github: %d users", len(MEM)); return
    except Exception as e: logging.warning("MEM github load fail %s", e)
    try:
        MEM = json.load(open(MEMF)); logging.info("MEM loaded from disk: %d users", len(MEM))
    except Exception: MEM = {}; logging.info("MEM empty start")

def mem_flush():
    with _mlock:
        if not _dirty[0]: return
        _dirty[0] = False; data = json.dumps(MEM, ensure_ascii=False)
    try:
        open(MEMF + ".tmp", "w").write(data); os.replace(MEMF + ".tmp", MEMF)
    except Exception as e: logging.warning("MEM disk write fail %s", e)
    if GH_TOKEN and GH_REPO:
        try:
            b = {"message": "mem", "content": base64.b64encode(data.encode()).decode()}
            if _sha[0]: b["sha"] = _sha[0]
            _sha[0] = _gh("PUT", "mem.json", b)["content"]["sha"]; logging.info("MEM pushed to github")
        except Exception as e:
            logging.warning("MEM github push fail %s", e); _dirty[0] = True; _sha[0] = None
            try: _sha[0] = _gh("GET", "mem.json")["sha"]
            except Exception: pass

def mem_loop():
    while True:
        time.sleep(20); mem_flush()

def user_mem(cid):
    with _mlock: return MEM.setdefault(str(cid), {"facts": "", "hist": []})

def touch(): _dirty[0] = True

# ---------- HTTP ----------
def _req(url, payload, key):
    h = dict(UA)
    if payload is not None: h["Content-Type"] = "application/json"
    if key: h["Authorization"] = "Bearer " + key
    return urllib.request.Request(url, data=json.dumps(payload).encode() if payload is not None else None, headers=h)

def _open(url, payload, key, timeout, anon, tries=3):
    """key calls: fail fast on 402/4xx, retry 5xx/429 briefly. anon: 1 req/45s, retry 402/503."""
    last = None
    for a in range(tries):
        if anon:
            with _lock_anon:
                w = _last_anon[0] + 46 - time.time()
                if w > 0: time.sleep(w)
                try:
                    with urllib.request.urlopen(_req(url, payload, None), timeout=timeout) as r:
                        d = r.read(); ct = r.headers.get("Content-Type") or ""
                    _last_anon[0] = time.time(); return d, ct
                except urllib.error.HTTPError as e:
                    _last_anon[0] = time.time(); last = e; logging.warning("anon HTTP %s", e.code)
                    if e.code not in (402, 429, 503): raise
                except Exception as e: _last_anon[0] = time.time(); last = e
        else:
            try:
                with urllib.request.urlopen(_req(url, payload, key), timeout=timeout) as r:
                    return r.read(), (r.headers.get("Content-Type") or "")
            except urllib.error.HTTPError as e:
                last = e; logging.warning("key HTTP %s %s %s", e.code, url.split("?")[0][-30:], e.read()[:200].decode("utf-8","ignore").replace("\n"," "))
                if e.code in (429, 502, 503, 504): time.sleep(2); continue
                raise
            except Exception as e: last = e; time.sleep(1)
    raise last

def llm(messages, model, timeout=75, max_tokens=None):
    """one model call. model None = anonymous Pollinations."""
    p = {"messages": messages}
    if max_tokens: p["max_tokens"] = max_tokens
    if model is None:
        p["model"] = "openai-fast"; d, _ = _open(ANON_TXT, p, None, 60, True)
    else:
        p["model"] = model; d, _ = _open(GEN_TXT, p, KEY, timeout, False)
    a = json.loads(d)["choices"][0]["message"]["content"].strip()
    if a.startswith("This key only") or (len(a) < 1500 and re.search(r"quest balance|only spends|insufficient|out of credit|pollen balance", a, re.I)):
        raise RuntimeError("balance message: " + a[:120])
    return a

def llm_chain(messages, timeout=75, models=None):
    if KEY:
        for m in (models or CHAIN):
            if cooling(m): continue
            try:
                a = llm(messages, m, timeout)
                if a: logging.info("CHAT via %s", m); return a, m
            except Exception as e:
                logging.warning("MODEL fail %s: %s", m, str(e)[:160])
                cool(m, 1200 if ("balance" in str(e) or "402" in str(e)) else 180)
    a = llm(messages, None); logging.info("CHAT via anonymous"); return a, "anonymous"

def has_ar(t): return bool(re.search(r"[\u0600-\u06FF]", t))
TEXTY = re.compile(r"(?:كتاب|اكتب|مكتوب|نص|عبار|جمل|بوستر|شعار|لوغو|logo|poster|text|caption|quote|banner|flyer|اسم)", re.I)

NOTXT = ", clean illustration, photographic artwork, no text, no letters, no words, no watermark, no user interface, not a screenshot"

def img_prompt(p):
    """translate to a clean English visual prompt; strip embedded text requests."""
    textish = bool(TEXTY.search(p)) or ('"' in p) or ("«" in p)
    try:
        sysm = ("Turn the user's image request into one detailed English prompt for an image generator "
                "(subject, style, lighting, composition). Output only the prompt. "
                + ("The image must contain NO text, letters or words. " if textish else ""))
        out = llm_chain([{"role": "system", "content": sysm}, {"role": "user", "content": p}], 45, CHEAP)[0]
        if re.search(r"balance|quest|pollen|credit|\$\d", out, re.I) or len(out) < 8: raise RuntimeError("bad prompt")
        return out[:900] + NOTXT, textish
    except Exception as e:
        logging.warning("prompt translate fail %s", e)
        return p + NOTXT, textish

def gen_image(prompt, size=1024):
    q = "?width=%d&height=%d&nologo=true&seed=%d" % (size, size, random.randint(1, 10**6))
    if KEY:
        for m in IMG_CHAIN:
            if cooling(m): continue
            try:
                d, ct = _open(GEN_IMG + urllib.parse.quote(prompt) + q + "&model=" + urllib.parse.quote(m, safe="/"), None, KEY, 120, False, 2)
                if "image" in ct: logging.info("IMAGE via %s", m); return d, m
                logging.warning("IMG %s not an image (%s)", m, ct)
            except Exception as e:
                logging.warning("IMG fail %s: %s", m, e); cool(m, 600)
    d, ct = _open(ANON_IMG + urllib.parse.quote(prompt) + q, None, None, 120, True)
    if "image" not in ct: raise RuntimeError("not an image")
    logging.info("IMAGE via anonymous"); return d, "anonymous"

# ---------- handlers ----------
async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text("هلا! اني بوت ذكاء اصطناعي مجاني وأتذكر محادثتنا.\n"
        "اكتب اي رسالة وراح اجاوبك.\nلتوليد صورة: /imagine وصف الصورة (او اكتب: صمم لي صورة ...)\n"
        "ملاحظة: نماذج الصور ما تكتب عربي صح داخل الصورة، فاطلب الصورة بدون كتابة.\n/forget لمسح ذاكرتي عنك")

async def forget(u: Update, c: ContextTypes.DEFAULT_TYPE):
    with _mlock: MEM.pop(str(u.effective_chat.id), None)
    touch(); await u.message.reply_text("تم مسح الذاكرة.")

async def imagine(u: Update, c: ContextTypes.DEFAULT_TYPE):
    p = " ".join(c.args).strip()
    if not p:
        await u.message.reply_text("اكتب وصف الصورة بعد الامر، مثلا:\n/imagine منظر غروب على نهر دجلة"); return
    await c.bot.send_chat_action(u.effective_chat.id, "upload_photo")
    msg = await u.message.reply_text("جاري توليد الصورة...")
    try:
        ep, textish = await asyncio.to_thread(img_prompt, p)
        data, model = await asyncio.to_thread(gen_image, ep)
        cap = p[:150]
        if textish: cap += "\n\nملاحظة: سويتها بدون كتابة لان النماذج تخربط الحروف العربية. ضيف النص بعدين بتطبيق تصميم."
        await u.message.reply_photo(io.BytesIO(data), caption=cap)
        logging.info("IMAGINE ok (%d bytes) via %s", len(data), model)
        await msg.delete()
    except Exception as e:
        logging.warning("IMAGINE fail %s", e)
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

SUMMARIZE = ("Update the memory notes about this user. Current notes:\n{facts}\n\nNew messages:\n{msgs}\n\n"
             "Return the updated notes only: short bullet list of durable facts (name, preferences, projects, language, ongoing topics). Max 1200 characters.")

def compress(cid):
    u = user_mem(cid)
    if len(u["hist"]) < 20: return
    old = u["hist"][:10]
    txt = "\n".join("%s: %s" % (m["role"], m["content"][:400]) for m in old)
    try:
        f = llm_chain([{"role": "user", "content": SUMMARIZE.format(facts=u["facts"] or "(none)", msgs=txt)}], 60, CHEAP)[0]
        u["facts"] = f[:1500]
    except Exception as e:
        logging.warning("compress fail %s", e)
    del u["hist"][:10]; touch()

async def chat(u: Update, c: ContextTypes.DEFAULT_TYPE):
    t = (u.message.text or "").strip()
    if not t: return
    if wants_image(t):
        c.args = [t]
        return await imagine(u, c)
    cid = u.effective_chat.id
    um = user_mem(cid)
    um["hist"].append({"role": "user", "content": t}); touch()
    await c.bot.send_chat_action(cid, "typing")
    try:
        sysm = SYS + ("\n\nKnown about the user:\n" + um["facts"] if um["facts"] else "")
        msgs = [{"role": "system", "content": sysm}] + um["hist"][-14:]
        ans, model = await asyncio.to_thread(llm_chain, msgs, 90)
        um["hist"].append({"role": "assistant", "content": ans}); touch()
        for i in range(0, len(ans), 4000):
            await u.message.reply_text(ans[i:i + 4000])
        logging.info("CHAT ok via %s, hist=%d facts=%d", model, len(um["hist"]), len(um["facts"]))
        asyncio.get_running_loop().run_in_executor(None, compress, cid)
    except Exception as e:
        logging.warning("CHAT fail %s", e)
        if um["hist"] and um["hist"][-1]["role"] == "user": um["hist"].pop()
        await u.message.reply_text("خدمة الذكاء الاصطناعي المجانية مضغوطة حاليا، ارسل رسالتك مرة ثانية بعد دقيقة.")

def selftest():
    if not KEY: return
    for m in CHAIN:
        t0 = time.time()
        try:
            a = llm([{"role": "user", "content": "Reply with the single word: ok"}], m, 60)
            logging.info("MODELTEST %s OK %.1fs %r", m, time.time() - t0, a[:60])
        except Exception as e: logging.warning("MODELTEST %s FAIL %.1fs %s", m, time.time() - t0, e)
    t0 = time.time()
    try:
        d, mm = gen_image("a red apple on a table, studio light", 512); logging.info("IMGTEST OK %s %d bytes %.1fs", mm, len(d), time.time() - t0)
    except Exception as e: logging.warning("IMGTEST FAIL %s", e)

def main():
    mem_load()
    threading.Thread(target=mem_loop, daemon=True).start()
    if os.environ.get("SELFTEST", "0") == "1": threading.Thread(target=selftest, daemon=True).start()
    marker = os.path.join(DATA, "marker.txt")
    logging.info("MARKER %s", ("exists since " + open(marker).read().strip()) if os.path.exists(marker) else "new")
    if not os.path.exists(marker): open(marker, "w").write(time.strftime("%Y-%m-%d %H:%M:%S"))
    app = ApplicationBuilder().token(TOKEN).build()
    async def on_err(u, c): logging.warning("handler error: %s", c.error)
    app.add_error_handler(on_err)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("imagine", imagine))
    app.add_handler(CommandHandler("forget", forget))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    logging.info("AIBOT starting")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
