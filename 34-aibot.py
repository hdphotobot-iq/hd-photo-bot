# AIBOT_VER=26
import os, io, re, json, time, base64, random, logging, asyncio, threading, urllib.request, urllib.parse, urllib.error
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, ContextTypes, filters
logging.basicConfig(level=logging.INFO)
for _n in ("httpx","httpcore","telegram","urllib3"): logging.getLogger(_n).setLevel(logging.WARNING)
TOKEN = os.environ["AI_BOT_TOKEN"]
KEY = os.environ.get("POLLINATIONS_KEY", "").strip()
GHM_TOKEN = os.environ.get("GH_MODELS_TOKEN", "").strip()
ORK = os.environ.get("OPENROUTER_KEY", "").strip()
NVK = os.environ.get("NVIDIA_API_KEY", "").strip()
NV_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NV_MODELS = ["nv:nvidia/nemotron-3.5-lightning-30b-a3b", "nv:moonshotai/kimi-k3.1-pro"]
OR_URL = "https://openrouter.ai/api/v1/chat/completions"
SITE_OR_MODELS = ["or:nvidia/nemotron-3-ultra-550b-a55b:free", "or:google/gemma-4-31b-it:free", "or:openrouter/free"]
OR_MODELS = ["or:openrouter/free", "or:nvidia/nemotron-3-ultra-550b-a55b:free", "or:google/gemma-4-31b-it:free"]
GHM_URL = "https://models.github.ai/inference/chat/completions"
GEN_TXT = "https://gen.pollinations.ai/v1/chat/completions"
GEN_IMG = "https://gen.pollinations.ai/image/"
ANON_TXT = "https://text.pollinations.ai/openai"
UA = {"User-Agent": "curl/8.5.0"}
# ordered chain, strongest first; every one is not paid-only on Pollinations
CHAIN = [m.strip() for m in os.environ.get("CHAT_CHAIN",
    "moonshotai/kimi-k3.1-pro,deepseek/deepseek-v4.1-flash,z-ai/glm-5.3,nvidia/nemotron-3-ultra,openai/gpt-oss-20b").split(",") if m.strip()]
IMG_CHAIN = [m.strip() for m in os.environ.get("IMG_CHAIN",
    "black-forest-labs/flux.1.1-pro,tongyi-mai/z-image-turbo").split(",") if m.strip()]
CHAIN = (NV_MODELS if NVK else []) + (OR_MODELS if ORK else []) + CHAIN
CHEAP = ["deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3", "openai/gpt-oss-20b"]
COOL = {}
def cool(m, secs): COOL[m] = time.time() + secs
def cooling(m): return COOL.get(m, 0) > time.time()
SYS = ("You are a friendly, smart assistant. Reply in the same language and dialect as the user. If the user writes Arabic, ALWAYS answer in natural Iraqi Arabic dialect (Baghdadi/southern Iraqi, e.g. شلونك، شكو ماكو، اكو، هسه، ابي، شنو، وين، زين، يمعود) and avoid stiff formal Modern Standard Arabic unless the user asks for it. "
       "Be clear and concise. Never write code or HTML pages in the chat. Do NOT mention websites, site building or site edits, and do not offer or suggest them, unless the user explicitly asks about a website. Never steer the conversation toward websites. You remember the user across conversations: use the 'Known about the user' notes below when relevant.")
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

# ---------- durable site jobs (survive restarts) ----------
def job_save(job):
    with _mlock: MEM.setdefault("__jobs__", {})[job["id"]] = job
    touch()
    try: mem_flush()
    except Exception as e: logging.warning("JOB flush fail %s", e)
def job_drop(jid):
    with _mlock: MEM.get("__jobs__", {}).pop(jid, None)
    touch()
    try: mem_flush()
    except Exception as e: logging.warning("JOB flush fail %s", e)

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

def orr_fin(messages, model, timeout=120, max_tokens=None):
    p = {"model": model, "messages": messages, "max_tokens": max_tokens or 8000}
    rq = urllib.request.Request(OR_URL, data=json.dumps(p).encode(), headers={"Authorization": "Bearer " + ORK, "Content-Type": "application/json", "HTTP-Referer": "https://hdphotobot-iq.github.io", "X-Title": "Rasd"})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r: j = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("or http %s %s" % (e.code, e.read()[:120].decode("utf-8", "ignore").replace("\n", " ")))
    ch = j["choices"][0]
    a = (ch["message"].get("content") or "").strip()
    if not a: raise RuntimeError("or empty reply")
    return a, ch.get("finish_reason")

def nv_fin(messages, model, timeout=25, max_tokens=None):
    p = {"model": model, "messages": messages, "max_tokens": max_tokens or 8000}
    rq = urllib.request.Request(NV_URL, data=json.dumps(p).encode(), headers={"Authorization": "Bearer " + NVK, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(rq, timeout=min(timeout, 25)) as r: j = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("nv http %s %s" % (e.code, e.read()[:120].decode("utf-8", "ignore").replace("\n", " ")))
    ch = j["choices"][0]
    a = (ch["message"].get("content") or "").strip()
    if not a: raise RuntimeError("nv empty reply")
    return a, ch.get("finish_reason")

def llm(messages, model, timeout=75, max_tokens=None):
    """one model call. model None = anonymous Pollinations."""
    if model and model.startswith("nv:"): return nv_fin(messages, model[3:], timeout, max_tokens)[0]
    if model and model.startswith("or:"): return orr_fin(messages, model[3:], max(timeout, 100), max_tokens)[0]
    if model and model.startswith("gh:"): return ghm_fin(messages, model[3:], timeout)[0]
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
    if KEY or ORK or NVK:
        for m in (models or CHAIN):
            if cooling(m): continue
            if not m.startswith(("or:", "nv:")) and not KEY: continue
            try:
                a = llm(messages, m, timeout)
                if a: logging.info("CHAT via %s", m); return a, m
            except Exception as e:
                logging.warning("MODEL fail %s: %s", m, str(e)[:160])
                cool(m, 1200 if ("balance" in str(e) or "402" in str(e)) else 180)
    if GHM_TOKEN and not models:
        for m in ("gh:openai/gpt-4.1", "gh:openai/gpt-4o"):
            if cooling(m): continue
            try:
                a = llm(messages, m)
                if a: logging.info("CHAT via %s", m); return a, m
            except Exception as e:
                logging.warning("MODEL fail %s: %s", m, str(e)[:160]); cool(m, 300)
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

CF_ACC = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_TOK = os.environ.get("CF_API_TOKEN", "").strip()
CF_MODELS = ["@cf/black-forest-labs/flux-1-schnell", "@cf/bytedance/stable-diffusion-xl-lightning"]

def cf_image(prompt):
    last = None
    for m in CF_MODELS:
        if cooling("cf:" + m): continue
        try:
            body = {"prompt": prompt[:1900]}
            if "flux" in m: body["steps"] = 8
            req = urllib.request.Request("https://api.cloudflare.com/client/v4/accounts/%s/ai/run/%s" % (CF_ACC, m),
                json.dumps(body).encode(), {"Authorization": "Bearer " + CF_TOK, "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read(); ct = r.headers.get("Content-Type", "")
            if "json" in ct:
                j = json.loads(raw); img = (j.get("result") or {}).get("image")
                if not img: raise RuntimeError("no image in reply")
                raw = base64.b64decode(img)
            if len(raw) < 5000: raise RuntimeError("tiny image")
            return raw, "cf:" + m
        except Exception as e:
            last = e; logging.warning("CF img fail %s: %s", m, str(e)[:120])
            if "429" in str(e) or "403" in str(e) or "401" in str(e): cool("cf:" + m, 600)
    raise RuntimeError("cf failed: %s" % last)

def gen_image(prompt, size=1024):
    if CF_ACC and CF_TOK:
        try: return cf_image(prompt)
        except Exception as e: logging.warning("CF chain failed %s", str(e)[:120])
    q = "?width=%d&height=%d&nologo=true&seed=%d" % (size, size, random.randint(1, 10**6))
    if KEY:
        for m in IMG_CHAIN:
            if cooling(m): continue
            for sz in (2048, 1536, 1024):
                qq = "?width=%d&height=%d&nologo=true&enhance=true&seed=%d" % (sz, sz, random.randint(1, 10**6))
                try:
                    d, ct = _open(GEN_IMG + urllib.parse.quote(prompt) + qq + "&model=" + urllib.parse.quote(m, safe="/"), None, KEY, 150, False, 1)
                    if "image" in ct: logging.info("IMAGE via %s at %d", m, sz); return d, m
                    logging.warning("IMG %s not an image (%s)", m, ct)
                except Exception as e:
                    logging.warning("IMG fail %s %d: %s", m, sz, str(e)[:120])
                    if "balance" in str(e) or "402" in str(e) or "403" in str(e): cool(m, 1200); break
    raise RuntimeError("no clean image route available")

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
        um = user_mem(u.effective_chat.id)
        if c.user_data.pop("img_edit", False) and um.get("img"):
            base = um["img"].replace(NOTXT, "")
            ep = await asyncio.to_thread(lambda: llm_chain([{"role": "system", "content": "You edit image-generation prompts. Given the previous English prompt and the user's requested change, output ONE new complete English prompt that applies the change and keeps everything else. Output only the prompt. The image must contain no text."}, {"role": "user", "content": "Previous prompt: " + base + "\nChange requested: " + p}], 45, CHEAP)[0])
            ep = ep[:900] + NOTXT; textish = False
        else:
            ep, textish = await asyncio.to_thread(img_prompt, p)
        data, model = await asyncio.to_thread(gen_image, ep)
        um["img"] = ep; touch()
        cap = "تفضل، هذي صورتك"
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

IMG_EDIT = re.compile(r"^\s*(?:(?:ضيف|اضف|أضف|زيد|غير|غيّر|بدل|بدّل|خلي|خلّي|عدل|عدّل|شيل|احذف|اجعل)\b.{0,80}\b(?:بالصورة|بالصوره|الصورة|الصوره|صورة|فيها|بيها|عليها|الخلفية|الخلفيه|اللون)|(?:add|change|make|remove|replace)\b.{0,60}\b(?:the image|the picture|the background|it)\b)", re.I)

def wants_image(t):
    t = t.strip()
    if re.search(r"(?:^|\s)(?:ارسم|ارسمي|draw|paint)\b", t, re.I): return True
    if re.search(AR_VERB + r"\s*(?:لي|لى|ل)?\s*(?:\S+\s+){0,2}?" + AR_NOUN, t): return True
    if re.match(r"\s*" + AR_NOUN + r"\b", t) and len(t) > 12: return True
    if re.search(r"\b(?:generate|create|make|design|imagine|show)\b[^.?!]{0,20}\b" + EN_NOUN, t, re.I): return True
    return False


# ---------- website builder (static sites on GitHub Pages) ----------
SITES_TOKEN = os.environ.get("GH_SITES_TOKEN", "").strip(); SITES_REPO = os.environ.get("GH_SITES_REPO", "").strip()
SITES_BASE = os.environ.get("SITES_BASE", "https://hdphotobot-iq.github.io/sites/")
GHM_SITE = []
SITE_CHAIN = (SITE_OR_MODELS if ORK else []) + GHM_SITE + ["deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3", "nvidia/nemotron-3-ultra"]
SITE_NOUN = r"(?:موقع|مواقع|صفحة\s*ويب|صفحه\s*ويب|صفحة هبوط|صفحه هبوط|لاندنج|website|web\s*site|web\s*page|landing\s*page)"
SITE_VERB = r"(?:انشئ|أنشئ|انشاء|إنشاء|اعمل|سوي|سوّي|صمم|صمّم|ابني|ابنِ|بناء|برمج|جهز|اريد|أريد|ابي|ابغى|ابغي|اعطني|create|build|make|design|generate|develop)"
DYN = re.compile(r"(?:قاعدة بيانات|قواعد بيانات|تسجيل دخول|تسجيل الدخول|حسابات المستخدمين|لوحة تحكم|بوابة دفع|دفع الكتروني|سلة شراء|database|backend|login system|user accounts|admin panel|payment|checkout|php|node\.?js|wordpress)", re.I)
EDIT = re.compile(r"(?:عدل|عدّل|غير|غيّر|بدل|بدّل|اضف|أضف|احذف|حسن|حسّن|خلي|edit|change|modify|update|add|remove)", re.I)

def wants_site(t):
    return bool(re.search(SITE_VERB + r"[^.?!\n]{0,40}?" + SITE_NOUN, t, re.I) or re.search(r"^\s*" + SITE_NOUN, t, re.I) and len(t) > 12)

EDIT2 = re.compile(r"(?:خلي|خلّي|خلى|ضيف|اضف|أضف|زيد|زد|حط|حطلي|ضع|اجعل|غير|غيّر|بدل|بدّل|عدل|عدّل|شيل|احذف|احذفي|حسن|حسّن|اظهر|أظهر|تظهر|وضح|كبر|صغر|لون|edit|change|modify|update|add|remove|make|show|put)", re.I)
SITE_REF = re.compile(r"(?:موقع|الموقع|الصفحة|الصفحه|بالموقع|site|page)", re.I)

def wants_site_edit(t, um):
    if not um.get("site") or time.time() - um.get("site_ts", time.time()) > 3 * 3600: return False
    if re.search(r"(?:موقع|site)\s*(?:جديد|ثاني|اخر|آخر|new|another)", t, re.I): return False
    return bool(EDIT2.search(t)) and bool(SITE_REF.search(t)) and not wants_image(t)

def site_slug_from_text(txt):
    m = re.search(re.escape(SITES_BASE) + r"([A-Za-z0-9_\-]+)", txt or "")
    return m.group(1) if m else None

EDIT_SYS = ("You modify an existing website by ADDING to it. Output ONLY these blocks and nothing else (no markdown, no explanations): "
    "<style>...</style> for CSS additions/overrides, <section id=\"new-1\">...</section> for new visible content, <script>...</script> for JS. Any block may be omitted. "
    "Match the existing look (colors and fonts are shown). Arabic RTL if the page is Arabic. Use inline SVG or canvas and plain JS for maps, charts and animations: no external libraries or images. "
    "To change existing text or elements, use CSS overrides or a script that edits the DOM with querySelector. Keep everything compact, under 7000 characters in total. Do not repeat the existing page.")

def page_digest(h):
    st = re.search(r"<style[^>]*>(.*?)</style>", h, re.S | re.I)
    heads = re.findall(r"<h[12][^>]*>(.*?)</h[12]>", h, re.S | re.I)
    heads = [re.sub(r"<[^>]+>", "", x).strip()[:60] for x in heads][:14]
    rt = re.search(r":root\s*\{[^}]*\}", h, re.S)
    return "Title: %s\nHeadings: %s\nCSS variables: %s\nStyle start: %s" % (
        (re.search(r"<title>(.*?)</title>", h, re.S | re.I) or [None, ""])[1].strip(), " | ".join(heads),
        rt.group(0)[:600] if rt else "-", (st.group(1)[:1200] if st else ""))

def apply_patch(prev, out):
    styles = re.findall(r"<style[^>]*>.*?</style>", out, re.S | re.I)
    secs = re.findall(r"<section\b.*?</section>", out, re.S | re.I)
    scripts = re.findall(r"<script\b[^>]*>.*?</script>", out, re.S | re.I)
    if not (styles or secs or scripts): raise RuntimeError("edit returned no usable blocks")
    h = prev
    if styles:
        i = h.lower().rfind("</head>"); i = i if i > 0 else 0
        h = h[:i] + "\n".join(styles) + "\n" + h[i:]
    if secs:
        l = h.lower(); i = l.rfind("<footer")
        if i < 0: i = l.rfind("</body>")
        if i < 0: i = len(h)
        h = h[:i] + "\n".join(secs) + "\n" + h[i:]
    if scripts:
        l = h.lower(); i = l.rfind("</body>")
        if i < 0: i = len(h)
        h = h[:i] + "\n".join(scripts) + "\n" + h[i:]
    return h

def edit_site_html(request, prev):
    msgs = [{"role": "system", "content": EDIT_SYS}, {"role": "user", "content": "Existing page summary:\n" + page_digest(prev) + "\n\nRequested change:\n" + request}]
    last = RuntimeError("no model")
    for m in [x for x in SITE_CHAIN if not cooling(x)] + [None]:
        try:
            out = gen_cont(msgs, m, "Continue exactly where you stopped. Output only the continuation, no repetition, no markdown.")
            h = apply_patch(prev, out)
            logging.info("SITE edit via %s: +%d chars", m, len(h) - len(prev))
            return h
        except Exception as e:
            last = e; logging.warning("SITE edit fail %s: %s", m, str(e)[:150])
            if m: cool(m, 1200 if "balance" in str(e) else 180)
    raise last

SITE_SYS = ("You are an expert web designer. Output ONLY one complete, self-contained HTML file (<!DOCTYPE html> ... </html>) with inline CSS and JS, no markdown, no explanations. "
    "Requirements: modern professional design, responsive (mobile first), smooth gradients, good spacing and typography, hero section, several content sections, call to action, footer. "
    "If the user writes Arabic, build in Arabic with dir=\"rtl\" lang=\"ar\" and use Google Fonts Cairo or Tajawal; write real, relevant Arabic copy (no lorem ipsum). "
    "Use no external images or libraries (use CSS gradients, inline SVG, emoji icons). Include small helpful JS (menu toggle, smooth scroll, simple animations). Static site only: no backend. "
    "Make forms (if any) front-end only with mailto: or a friendly message. "
    "IMPORTANT: keep the whole file under 16000 characters: concise CSS, compact JS, 5-6 sections, finish with </html>.")

def _strip_html(a):
    m = re.search(r"```(?:html)?\s*(.*?)```", a, re.S | re.I)
    if m and "<html" in m.group(1).lower(): a = m.group(1)
    i = a.lower().find("<!doctype")
    if i < 0: i = a.lower().find("<html")
    if i > 0: a = a[i:]
    j = a.lower().rfind("</html>")
    if j > 0: a = a[:j + 7]
    return a.strip()

AZ_MAP = {"openai/gpt-4.1": "gpt-4.1", "openai/gpt-4o": "gpt-4o", "deepseek/deepseek-v3-0324": "DeepSeek-V3-0324"}
def ghm_fin(messages, model, timeout=120):
    last = None
    for url, mname in ((GHM_URL, model), ("https://models.inference.ai.azure.com/chat/completions", AZ_MAP.get(model, model))):
        p = {"model": mname, "messages": messages, "max_tokens": 4000}
        req = urllib.request.Request(url, data=json.dumps(p).encode(), method="POST", headers={
            "Authorization": "Bearer " + GHM_TOKEN, "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": "aibot"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(); st = r.status
            try: d = json.loads(raw)
            except Exception: last = RuntimeError("ghm non-json %s status=%s body=%r" % (url[8:30], st, raw[:120])); continue
            ch = d["choices"][0]
            return (ch["message"]["content"] or "").strip(), ch.get("finish_reason")
        except urllib.error.HTTPError as e:
            last = RuntimeError("ghm HTTP %s %s %s" % (e.code, url[8:30], e.read()[:200].decode("utf-8", "ignore").replace("\n", " ")))
        except Exception as e: last = e
    raise last

def llm_fin(messages, model, timeout=120, max_tokens=None):
    if model and model.startswith("nv:"): return nv_fin(messages, model[3:], timeout, max_tokens)
    if model and model.startswith("or:"): return orr_fin(messages, model[3:], max(timeout, 100), max_tokens)
    if model and model.startswith("gh:"): return ghm_fin(messages, model[3:], timeout)
    p = {"messages": messages}
    if max_tokens: p["max_tokens"] = max_tokens
    if model is None:
        p["model"] = "openai-fast"; d, _ = _open(ANON_TXT, p, None, 100, True)
    else:
        p["model"] = model; d, _ = _open(GEN_TXT, p, KEY, timeout, False)
    ch = json.loads(d)["choices"][0]
    a = (ch["message"]["content"] or "").strip()
    if a.startswith("This key only") or (len(a) < 1500 and re.search(r"quest balance|only spends|insufficient|out of credit|pollen balance", a, re.I)):
        raise RuntimeError("balance message: " + a[:120])
    return a, ch.get("finish_reason")

def gen_cont(msgs, model, cont="Continue the HTML exactly from where it stopped. Output only the continuation (raw code, no markdown fences, no repetition). Finish the page with </html>."):
    """generate long output; when cut by length, ask to continue (anonymous model caps ~1k tokens)."""
    acc = ""
    for i in range(14):
        m2 = list(msgs)
        if acc: m2 += [{"role": "assistant", "content": acc}, {"role": "user", "content": cont}]
        a, fin = llm_fin(m2, model, 120, 12000)
        if acc: a = re.sub(r"^```(?:html)?\s*", "", a)
        acc = (acc + a) if acc else a
        if "</html>" in acc.lower() or fin != "length": break
        if len(acc) > 60000: break
    return acc

def _salvage(h):
    """close a truncated html document so it still renders."""
    l = h.lower()
    if "</html>" in l: return h
    if l.count("<script") > l.count("</script>"): h = h[:l.rfind("<script")]
    k = h.rfind(">")
    if k > 0: h = h[:k + 1]
    if h.lower().count("<style") > h.lower().count("</style>"): return h
    return h + "\n</body>\n</html>"

def check_site(h, ar=False):
    l = h.lower(); bad = []
    if not l.lstrip().startswith("<!doctype html"): bad.append("must start with <!DOCTYPE html>")
    if "</html>" not in l: bad.append("missing </html>")
    if "```" in h: bad.append("contains markdown fences")
    if len(h) < 6000: bad.append("too short, add more sections and content")
    if "<meta name=\"viewport\"" not in l and "<meta name='viewport'" not in l: bad.append("missing viewport meta")
    if "<title>" not in l: bad.append("missing <title>")
    if "<h1" not in l: bad.append("missing <h1>")
    if l.count("<section") < 3: bad.append("needs at least 3 <section> blocks")
    if ar and 'dir="rtl"' not in l and "dir='rtl'" not in l: bad.append('Arabic page needs dir="rtl" lang="ar"')
    if abs(l.count("<script") - l.count("</script>")) > 0: bad.append("unbalanced <script> tags")
    if abs(l.count("<style") - l.count("</style>")) > 0: bad.append("unbalanced <style> tags")
    if abs(l.count("<div") - l.count("</div>")) > 2: bad.append("unbalanced <div> tags")
    if "lorem ipsum" in l: bad.append("remove lorem ipsum placeholder text")
    return bad

def build_site_html(request, prev=None):
    msgs = [{"role": "system", "content": SITE_SYS}]
    if prev: msgs.append({"role": "user", "content": "Current site HTML:\n" + prev[:60000] + "\n\nApply this change and return the full updated HTML only:\n" + request})
    else: msgs.append({"role": "user", "content": request})
    last = RuntimeError("no model")
    cands = [m for m in SITE_CHAIN if not cooling(m)] + [None]
    for m in cands:
        try:
            a = gen_cont(msgs, m)
            h = _strip_html(a)
            logging.info("SITE gen %s: %d chars, closed=%s", m, len(h), "</html>" in h.lower())
            if "</html>" not in h.lower() and len(h) > 7000: h = _salvage(h)
            if "</html>" in h.lower() and len(h) > 1500: return h
            last = RuntimeError("incomplete html (%d chars) via %s" % (len(h), m))
        except Exception as e:
            last = e; logging.warning("SITE gen fail %s: %s", m, str(e)[:150])
            if m: cool(m, 1200 if "balance" in str(e) else 180)
    raise last

def _sgh(method, path, body=None):
    req = urllib.request.Request("https://api.github.com/repos/%s/contents/%s" % (SITES_REPO, path),
        data=json.dumps(body).encode() if body else None, method=method,
        headers={"Authorization": "Bearer " + SITES_TOKEN, "Accept": "application/vnd.github+json", "User-Agent": "aibot"})
    with urllib.request.urlopen(req, timeout=40) as r: return json.loads(r.read())

def site_publish(slug, html):
    path = "sites/%s/index.html" % slug if False else "%s/index.html" % slug
    sha = None
    try: sha = _sgh("GET", path)["sha"]
    except urllib.error.HTTPError as e:
        if e.code != 404: raise
    b = {"message": "site " + slug, "content": base64.b64encode(html.encode()).decode()}
    if sha: b["sha"] = sha
    _sgh("PUT", path, b)
    url = SITES_BASE + slug + "/"
    live = False
    for _ in range(30):
        time.sleep(6)
        try:
            with urllib.request.urlopen(urllib.request.Request(url + "?t=%d" % time.time(), headers=UA), timeout=20) as r:
                body = r.read(900000).decode("utf-8", "ignore")
                if r.status == 200 and "</html>" in body.lower() and body.strip() == html.strip(): live = True; break
        except Exception: pass
    return url, live

def site_current(slug):
    r = _sgh("GET", "%s/index.html" % slug)
    return base64.b64decode(r["content"]).decode("utf-8", "ignore")

def why(e):
    t = str(e)
    if "balance" in t or "402" in t or "FREE_LIMIT" in t or "Free limit" in t: return "حد الاستخدام المجاني للنموذج"
    if "incomplete" in t or "no usable" in t: return "النموذج قطع الرد قبل ما يكمل"
    if "timed out" in t or "Name or service" in t: return "مشكلة اتصال بالنموذج"
    return "خطأ مؤقت من النموذج"

async def make_site(u, c, t, um, edit=False, slug=None, job=None):
    cid = u.effective_chat.id
    if not (SITES_TOKEN and SITES_REPO):
        await u.message.reply_text("خدمة بناء المواقع مو مفعلة حاليا."); return
    if DYN.search(t) and not edit:
        await u.message.reply_text("اقدر ابني مواقع ثابتة فقط (واجهة وصفحات، بدون قاعدة بيانات او تسجيل دخول او دفع). "
                                   "اذا تريد اسوي لك النسخة الثابتة (التصميم والمحتوى) اكتب: سوي نسخة ثابتة، او وصف موقعك بدون هذي الميزات.")
        return
    if edit: slug = slug or um.get("site")
    msg = await u.message.reply_text("جاري تعديل الموقع على نفس الرابط... " if edit else "جاري بناء الموقع ورفعه... ياخذ من دقيقة الى ثلاث دقائق.")
    if not edit: slug = "s" + "".join(random.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(7))
    if job is None:
        job = {"id": "%s_%d" % (cid, int(time.time())), "cid": cid, "text": t, "edit": bool(edit), "slug": slug, "ts": time.time(), "tries": 0}
    job["slug"] = slug; job["tries"] = job.get("tries", 0)
    await asyncio.to_thread(job_save, job)
    logging.info("SITE start edit=%s slug=%s req=%r job=%s", edit, slug, t[:80], job["id"])
    ar = has_ar(t) or True
    html = None; err = None
    for attempt in range(1, 5):
        try:
            await c.bot.send_chat_action(cid, "typing")
            if edit:
                prev = await asyncio.to_thread(site_current, slug)
                html = await asyncio.to_thread(edit_site_html, t, prev)
            else:
                html = await asyncio.to_thread(build_site_html, t)
                issues = check_site(html, has_ar(t))
                if issues:
                    logging.warning("SITE check failed: %s", "; ".join(issues))
                    try:
                        h2 = await asyncio.to_thread(build_site_html, "Fix these problems and return the full corrected HTML: " + "; ".join(issues) + ". Original request: " + t, html)
                        if len(check_site(h2, has_ar(t))) < len(issues): html = h2
                    except Exception as e: logging.warning("SITE rebuild fail %s", str(e)[:150])
            url, live = await asyncio.to_thread(site_publish, slug, html)
            break
        except Exception as e:
            err = e; html = None
            logging.warning("SITE attempt %d fail (%s): %s", attempt, why(e), str(e)[:200])
            if attempt < 4:
                try: await msg.edit_text("المحاولة %d ما نجحت (%s). اعيد المحاولة تلقائياً، لا تكتب شي..." % (attempt, why(e)))
                except Exception: pass
                await asyncio.sleep(45)
    if html is None:
        logging.warning("SITE gave up after 4 attempts: %s", str(err)[:200])
        await msg.edit_text("حاولت 4 مرات وفشلت بسبب: %s. الموقع الحالي ما تغير. اكتب نفس الطلب مرة ثانية وراح اكمل من جديد." % why(err))
        await asyncio.to_thread(job_drop, job["id"])
        return
    try:
        if live:
            with urllib.request.urlopen(urllib.request.Request(url + "?v=%d" % time.time(), headers=UA), timeout=25) as r: lb = r.read(500000).decode("utf-8", "ignore")
            if len(lb) < 0.9 * len(html) or "</html>" not in lb.lower():
                logging.warning("SITE live mismatch %d vs %d, republishing", len(lb), len(html))
                url, live = await asyncio.to_thread(site_publish, slug, html)
            else: logging.info("SITE verified live %d bytes issues_left=%s", len(lb), check_site(lb, True))
    except Exception as e: logging.warning("SITE verify fail %s", str(e)[:150])
    um["site"] = slug; um["site_ts"] = time.time()
    um["hist"].append({"role": "user", "content": t}); um["hist"].append({"role": "assistant", "content": "[تم %s الموقع: %s]" % ("تعديل" if edit else "بناء", url)}); touch()
    txt = ("تم %s الموقع:\n%s" % ("تعديل" if edit else "انشاء", url)) + ("" if live else "\n(اذا ما فتح، انتظر دقيقة لان الاستضافة تحتاج وقت للنشر)")
    txt += "\n\nلتعديل الموقع رد على هذي الرسالة واكتب التعديل (مثل: ضيف قسم ...)."
    await msg.edit_text(txt)
    await asyncio.to_thread(job_drop, job["id"])
    logging.info("SITE ok edit=%s %s live=%s bytes=%d", edit, url, live, len(html))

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
    cid = u.effective_chat.id
    um = user_mem(cid)
    rt = u.message.reply_to_message
    rslug = site_slug_from_text((rt.text or rt.caption or "") if rt else "") if rt else None
    if rslug and (EDIT2.search(t) or SITE_REF.search(t)) and not wants_site(t) and not wants_image(t):
        return await make_site(u, c, t, um, True, rslug)
    if wants_site_edit(t, um): return await make_site(u, c, t, um, True)
    if wants_site(t): return await make_site(u, c, t, um)
    if um.get("img") and IMG_EDIT.search(t) and not wants_site(t):
        c.args = [t]; c.user_data["img_edit"] = True
        return await imagine(u, c)
    if wants_image(t):
        c.args = [t]
        return await imagine(u, c)
    um["hist"].append({"role": "user", "content": t}); touch()
    await c.bot.send_chat_action(cid, "typing")
    try:
        sysm = SYS + ("\n\nKnown about the user:\n" + um["facts"] if um["facts"] else "")
        msgs = [{"role": "system", "content": sysm}] + um["hist"][-14:]
        ans, model = await asyncio.to_thread(llm_chain, msgs, 90)
        if re.search(r"<!doctype|<html|```html|<body", ans, re.I):
            ans = "ما اكتب اكواد داخل المحادثة. اذا تريد موقع اكتب مثلا: انشئ موقع لـ (الموضوع) وراح ابنيه واسلمك رابط جاهز وشغال."
        um["hist"].append({"role": "assistant", "content": ans}); touch()
        for i in range(0, len(ans), 4000):
            await u.message.reply_text(ans[i:i + 4000])
        logging.info("CHAT ok via %s, hist=%d facts=%d", model, len(um["hist"]), len(um["facts"]))
        asyncio.get_running_loop().run_in_executor(None, compress, cid)
    except Exception as e:
        logging.warning("CHAT fail %s", e)
        if um["hist"] and um["hist"][-1]["role"] == "user": um["hist"].pop()
        await u.message.reply_text("خدمة الذكاء الاصطناعي المجانية مضغوطة حاليا، ارسل رسالتك مرة ثانية بعد دقيقة.")

def selftest2():
    time.sleep(8)
    for m in OR_MODELS if ORK else []:
        t0 = time.time()
        try:
            a = llm([{"role": "user", "content": "In one short Arabic sentence, say hello and name your model family."}], m, 100)
            logging.info("MODELTEST %s OK %.1fs %r", m, time.time() - t0, a[:90])
        except Exception as e: logging.warning("MODELTEST %s FAIL %.1fs %s", m, time.time() - t0, str(e)[:120])
    try:
        a, m = llm_chain([{"role": "user", "content": "اكتب جملة قصيرة عن العراق"}], 100)
        logging.info("CHAINTEST via %s OK %r", m, a[:90])
    except Exception as e: logging.warning("CHAINTEST FAIL %s", str(e)[:120])
    t0 = time.time()
    try:
        d, mm = gen_image("a red apple on a table, studio light", 512); logging.info("IMGTEST OK %s %d bytes %.1fs", mm, len(d), time.time() - t0)
    except Exception as e: logging.warning("IMGTEST FAIL %s", str(e)[:150])

def selftest():
    if not KEY and not ORK: return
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

def ghmdiag():
    for url, body in (("https://models.github.ai/catalog/models", None), ("https://models.github.ai/inference/chat/completions", {"model": "openai/gpt-4.1", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}), ("https://api.github.com/rate_limit", None)):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, method="POST" if body else "GET", headers={"Authorization": "Bearer " + GHM_TOKEN, "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "aibot"})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read(300); logging.info("GHMDIAG %s status=%s ct=%s server=%s body=%r", url[8:50], r.status, r.headers.get("Content-Type"), r.headers.get("Server"), raw[:150])
        except urllib.error.HTTPError as e: logging.info("GHMDIAG %s HTTP %s %r", url[8:50], e.code, e.read()[:150])
        except Exception as e: logging.info("GHMDIAG %s ERR %s", url[8:50], e)

def sitetest_edit():
    t0 = time.time()
    try:
        prev = site_current("demo-cyber")
        h = edit_site_html("خلي بل موقع جميع خراط لعالم وتضهر خيوط الهجمات الامن السيبراني الدوليه", prev)
        logging.info("SITETEST edit html %d -> %d chars in %.0fs", len(prev), len(h), time.time() - t0)
        url, live = site_publish("demo-cyber", h)
        with urllib.request.urlopen(urllib.request.Request(url + "?v=%d" % time.time(), headers=UA), timeout=25) as r: lb = r.read(500000).decode("utf-8", "ignore")
        logging.info("SITETEST edit live=%s same_url=%s has_new=%s bytes=%d total=%.0fs", live, url, ("new-1" in lb), len(lb), time.time() - t0)
    except Exception as e: logging.warning("SITETEST edit FAIL %s", str(e)[:300])

def sitetest():
    if os.environ.get("SITETEST") == "edit": return sitetest_edit()
    try:
        t0 = time.time()
        h = build_site_html("انشئ موقع احترافي لشركة امن سيبراني عراقية اسمها (درع) يعرض الخدمات والفحص الامني والتواصل")
        logging.info("SITETEST html %d chars in %.0fs", len(h), time.time() - t0)
        url, live = site_publish("demo-cyber", h)
        logging.info("SITETEST url=%s live=%s total=%.0fs", url, live, time.time() - t0)
    except Exception as e: logging.warning("SITETEST FAIL %s", str(e)[:300])

def apply_brand():
    import glob, uuid
    api = "https://api.telegram.org/bot%s/" % TOKEN
    def call(method, fields, files=None):
        b = "----b" + uuid.uuid4().hex; body = b""
        for k, v in fields.items(): body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, k, v)).encode()
        for k, (fn, data, ct) in (files or {}).items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n" % (b, k, fn, ct)).encode() + data + b"\r\n"
        body += ("--%s--\r\n" % b).encode()
        req = urllib.request.Request(api + method, data=body, headers={"Content-Type": "multipart/form-data; boundary=" + b})
        try:
            with urllib.request.urlopen(req, timeout=60) as r: return json.loads(r.read()).get("ok")
        except urllib.error.HTTPError as e: return "HTTP %s %s" % (e.code, e.read()[:150].decode("utf-8", "ignore"))
        except Exception as e: return "ERR %s" % str(e)[:100]
    name = os.environ.get("BRAND_NAME", "رصد")
    r1 = call("setMyName", {"name": name})
    r2 = call("setMyDescription", {"description": "رصد: بوت ذكاء اصطناعي مجاني. اسالني اي شي بالعربي، ولّد صور، او اطلب مني بناء موقع كامل واسلمك رابطه جاهز وشغال."})
    r3 = call("setMyShortDescription", {"short_description": "ذكاء اصطناعي: دردشة، صور، وبناء مواقع برابط جاهز"})
    logging.info("BRAND name=%s desc=%s short=%s", r1, r2, r3)
    fs = sorted(glob.glob("*-logo*.png"))
    if fs:
        data = open(fs[-1], "rb").read()
        r4 = call("setMyProfilePhoto", {"photo": json.dumps({"type": "static", "photo": "attach://logo"})}, {"logo": ("logo.png", data, "image/png")})
        logging.info("BRAND photo=%s file=%s bytes=%d", r4, fs[-1], len(data))
    else: logging.warning("BRAND no logo file")

class _FM:
    def __init__(self, bot, cid): self.bot = bot; self.cid = cid
    async def reply_text(self, text, **kw): return await self.bot.send_message(self.cid, text, **kw)
class _FU:
    def __init__(self, bot, cid):
        self.message = _FM(bot, cid)
        class _C: pass
        self.effective_chat = _C(); self.effective_chat.id = cid
class _FC:
    def __init__(self, bot): self.bot = bot

async def resume_jobs(app):
    await asyncio.sleep(5)
    jobs = list((MEM.get("__jobs__") or {}).values())
    logging.info("JOBS pending at startup: %d", len(jobs))
    for job in jobs:
        cid = job["cid"]; bot = app.bot
        try:
            if time.time() - job.get("ts", 0) > 3 * 3600 or job.get("tries", 0) >= 3:
                await bot.send_message(cid, "طلب %s الموقع اللي ارسلته انقطع بسبب تحديث للبوت وما قدرت اكمله (مضى وقت طويل او فشل اكثر من مرة). ارسل الطلب مرة ثانية وراح انفذه." % ("تعديل" if job.get("edit") else "بناء"))
                await asyncio.to_thread(job_drop, job["id"]); logging.info("JOB dropped %s", job["id"]); continue
            job["tries"] = job.get("tries", 0) + 1; await asyncio.to_thread(job_save, job)
            await bot.send_message(cid, "تحديث للبوت قاطع طلبك قبل شوي. دا اكمله الان تلقائياً من نفس النقطة، لا تعيد ارسال الطلب.")
            logging.info("JOB resume %s tries=%d", job["id"], job["tries"])
            asyncio.create_task(make_site(_FU(bot, cid), _FC(bot), job["text"], user_mem(cid), job.get("edit", False), job.get("slug"), job))
        except Exception as e:
            logging.warning("JOB resume fail %s %s", job.get("id"), str(e)[:150])

def main():
    if os.environ.get("BRAND") == "1": threading.Thread(target=apply_brand, daemon=True).start()
    mem_load()
    threading.Thread(target=mem_loop, daemon=True).start()
    logging.info("AIBOT_VER 26 ORK=%s NVK=%s chain=%s", bool(ORK), bool(NVK), ",".join(CHAIN[:4]))
    threading.Thread(target=selftest2, daemon=True).start()
    if os.environ.get("SELFTEST", "0") == "1": threading.Thread(target=selftest, daemon=True).start()
    if os.environ.get("SITETEST") in ("1", "edit"): threading.Thread(target=sitetest, daemon=True).start()
    marker = os.path.join(DATA, "marker.txt")
    logging.info("MARKER %s", ("exists since " + open(marker).read().strip()) if os.path.exists(marker) else "new")
    if not os.path.exists(marker): open(marker, "w").write(time.strftime("%Y-%m-%d %H:%M:%S"))
    async def _post_init(a): asyncio.create_task(resume_jobs(a))
    app = ApplicationBuilder().token(TOKEN).concurrent_updates(True).post_init(_post_init).build()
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
