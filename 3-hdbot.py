import logging; logging.basicConfig(level=logging.INFO)
for _n in ("httpx","httpcore","telegram","urllib3"): logging.getLogger(_n).setLevel(logging.WARNING)
import logging
from PIL import Image, ImageChops, ImageFilter, ImageEnhance

def _rng(ch, lo, hi):
    return ch.point(lambda v: 255 if lo <= v <= hi else 0)

def _keep_big(m, frac=0.12):
    w, h = m.size; px = m.load(); lab = {}; comps = []
    for y0 in range(h):
        for x0 in range(w):
            if px[x0, y0] > 127 and (x0, y0) not in lab:
                st = [(x0, y0)]; lab[(x0, y0)] = len(comps); pts = []
                while st:
                    x, y = st.pop(); pts.append((x, y))
                    for dx, dy in ((1,0),(-1,0),(0,1),(0,-1)):
                        n = (x+dx, y+dy)
                        if 0 <= n[0] < w and 0 <= n[1] < h and px[n] > 127 and n not in lab:
                            lab[n] = len(comps); st.append(n)
                comps.append(pts)
    out = Image.new("L", m.size, 0)
    if not comps: return out
    tot = w * h; keep = []
    for c in comps:
        a = len(c) / tot
        edge = any(x in (0, w - 1) or y in (0, h - 1) for x, y in c)
        if a > 0.2 or (edge and a > 0.02): continue      # big / border-touching = background, not a person's skin
        keep.append(c)
    if not keep: return out
    big = max(len(c) for c in keep); o = out.load()
    for c in keep:
        if len(c) >= big * frac:
            for p in c: o[p] = 255
    return out

def skin_mask(im, hard=False):
    """Soft mask of SKIN only: strict skin core, grown into nearby looser skin tones (jaw/neck/shadow),
    holes closed, dark features (hair, brows, eyes, mustache) and white/pink cloth excluded."""
    small = im.copy(); small.thumbnail((900, 900))
    y, cb, cr = small.convert("YCbCr").split()
    core = ImageChops.multiply(ImageChops.multiply(_rng(cb, 90, 116), _rng(cr, 138, 166)), _rng(y, 70, 235))
    core = core.filter(ImageFilter.MedianFilter(5)).filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))
    t = core.copy(); t.thumbnail((200, 200))
    t = _keep_big(t, 0.12).resize(core.size, Image.NEAREST)
    core = ImageChops.multiply(core, t)
    loose = ImageChops.multiply(ImageChops.multiply(_rng(cb, 88, 115), _rng(cr, 134, 168)), _rng(y, 45, 240))
    near = core.filter(ImageFilter.MaxFilter(25))
    m = ImageChops.lighter(core, ImageChops.multiply(loose, near))
    m = m.filter(ImageFilter.MaxFilter(21)).filter(ImageFilter.MinFilter(21))      # close holes
    m = m.filter(ImageFilter.MedianFilter(7))
    # soft darkness weight: eyebrows / mustache / eyes / hair get little or no lift
    wgt = y.filter(ImageFilter.GaussianBlur(1)).point(lambda v: 0 if v < 50 else (255 if v > 95 else int((v - 50) * 255 / 45)))
    m = ImageChops.multiply(m, wgt)
    if hard: return m
    return m.filter(ImageFilter.GaussianBlur(3)).resize(im.size, Image.BILINEAR)

def _lum_detail(img, r):
    y = img.convert("L"); b = y.filter(ImageFilter.GaussianBlur(r))
    return y, b

def skin_stats(im, mask):
    """weighted mean (Y, Cb, Cr) of skin"""
    sm = im.copy(); sm.thumbnail((400, 400)); mm = mask.resize(sm.size)
    ycc = sm.convert("YCbCr"); out = []
    wsum = sum(mm.getdata()) or 1
    for ch in ycc.split():
        out.append(sum(a * b for a, b in zip(ch.getdata(), mm.getdata())) / wsum)
    return out

def prettify(im, orig=None, strength=1.0, target_y=170, tex=0.22, smooth=0.85, ref_cb=117, ref_cr=148, tint=0.2):
    """Fair, even, natural skin (Remini-like): adaptive tonal lift of the skin base to a fair level, gentle
    smoothing, real detail blended back, chroma moved toward fair pink-beige (not orange). Skin only.
    No geometry change, no generative model."""
    import math
    im = im.convert("RGB"); W, H = im.size
    mask = skin_mask(im).point(lambda v: int(v * strength))
    my, mcb, mcr = skin_stats(im, mask)
    mv = min(max(my, 60), 230)
    gamma = min(0.95, max(0.52, math.log(target_y / 255.0) / math.log(mv / 255.0)))
    logging.info("SKIN stats Y=%.0f Cb=%.0f Cr=%.0f gamma=%.2f", my, mcb, mcr, gamma)
    y, cb, cr = im.convert("YCbCr").split()
    r = max(4, W // 150)
    base = y.filter(ImageFilter.GaussianBlur(r))
    lifted = base.point(lambda v: int(255 * ((v / 255.0) ** gamma)))
    delta = ImageChops.subtract(lifted, base, 1, 128)
    delta = Image.composite(delta, Image.new("L", im.size, 128), mask)
    y2 = ImageChops.add(y, delta, 1, -128)
    sm = y2.filter(ImageFilter.GaussianBlur(max(1.5, W / 420)))
    ym = Image.composite(Image.blend(y2, sm, smooth), y2, mask)
    if orig is not None and tex > 0:
        o = orig.convert("L").resize(im.size, Image.LANCZOS)
        rr = max(1.5, W / 900)
        od = ImageChops.subtract(o, o.filter(ImageFilter.GaussianBlur(rr)), 1, 128)
        diff = od.point(lambda v: int(128 + (v - 128) * tex))
        diff = Image.composite(diff, Image.new("L", im.size, 128), mask)
        ym = ImageChops.add(ym, diff, 1, -128)
    # shift skin chroma toward fair pink-beige target (keeps relative variation, removes orange/tan cast)
    dcb = (ref_cb - mcb) * tint; dcr = (ref_cr - mcr) * tint
    cb2 = Image.composite(cb.point(lambda v: max(0, min(255, int(128 + (v + dcb - 128) * 1.12)))), cb, mask)
    cr2 = Image.composite(cr.point(lambda v: max(0, min(255, int(128 + (v + dcr - 128) * 1.12)))), cr, mask)
    return Image.merge("YCbCr", (ym, cb2, cr2)).convert("RGB")
"""Ordered fallback chain of free HF Space enhancers. Each link: fn(src_path)->out_path. GPU links share one ZeroGPU quota."""
import os, time, logging
from PIL import Image
from gradio_client import Client, handle_file

TOK = os.environ.get("HF_TOKEN")
_clients = {}
def cl(space):
    if space not in _clients: _clients[space] = Client(space, verbose=False, token=TOK)
    return _clients[space]
def drop(space): _clients.pop(space, None)

def cap(src, m):
    im = Image.open(src).convert("RGB"); w, h = im.size
    if max(w, h) > m:
        s = m / max(w, h); im = im.resize((int(w*s), int(h*s)), Image.LANCZOS)
    p = src + f".c{m}.jpg"; im.save(p, quality=97); return p

def pick(r):
    if isinstance(r, (list, tuple)): r = r[-1] if len(r) > 1 and not isinstance(r[0], (list, tuple)) and False else r[0]
    if isinstance(r, dict): r = r.get("path") or r.get("image")
    return r

def l_codeformer(src):
    r = cl("sczhou/CodeFormer").predict(handle_file(src), True, True, True, 4, 0.7, api_name="/inference")
    return r[0] if isinstance(r[0], str) else r[0]["path"]

def l_finegrain(src):
    s = cap(src, 1024)
    r = cl("finegrain/finegrain-image-enhancer").predict(handle_file(s), "masterpiece, best quality, highres, sharp detailed photo",
        "worst quality, low quality, normal quality, blurry", 42, 2, 0.6, 1.0, 6, 112, 144, 0.35, 18, "DDIM", api_name="/process")
    return r[1] if isinstance(r, (list, tuple)) else r

def l_phips(src):
    s = cap(src, 1000)
    r = cl("Phips/Upscaler").predict(handle_file(s), "4xRealWebPhoto_v4_dat2", api_name="/upscale_image")
    return r[1]

def l_realesrgan(src):
    s = cap(src, 1280)
    return cl("Nick088/Real-ESRGAN_Pytorch").predict(handle_file(s), "4", api_name="/predict")

def _combo(space, face, up, m):
    def f(src):
        s = cap(src, m)
        r = cl(space).predict([{"image": handle_file(s)}], face, up, 4, "retinaface_resnet50", 10, False, False, True, api_name="/inference")
        for it in r[0]:
            p = it["image"] if isinstance(it, dict) else it
            if isinstance(p, dict): p = p.get("path")
            if p and not any(k in os.path.basename(p) for k in ("_cropped_faces", "_restored_faces", "_cmp")): return p
        raise RuntimeError("no output")
    return f

def l_leonel(src):
    r = cl("leonelhs/CodeFormer").predict(handle_file(cap(src, 800)), api_name="/predict")
    p = r[1] if isinstance(r, (list, tuple)) else r
    return p["path"] if isinstance(p, dict) else p

# IDENTITY-PRESERVING chain: pure super-resolution only, NO face repainting (no CodeFormer/GFPGAN/diffusion).
def _sr_cpu(space, m, sc=2):
    def f(src):
        s = cap(src, m)
        r = cl(space).predict([{"image": handle_file(s)}], None, "SRVGG, realesr-general-x4v3.pth", sc, "retinaface_resnet50", 10, False, False, True, api_name="/inference")
        for it in r[0]:
            p = it["image"] if isinstance(it, dict) else it
            if isinstance(p, dict): p = p.get("path")
            if p and not any(k in os.path.basename(p) for k in ("_cropped_faces", "_restored_faces", "_cmp")): return p
        raise RuntimeError("no output")
    return f
CHAIN = [
    ("Phips DAT photo upscaler GPU (no face repaint)", "Phips/Upscaler", True, l_phips),
    ("Real-ESRGAN x4 GPU (no face repaint)", "Nick088/Real-ESRGAN_Pytorch", True, l_realesrgan),
    ("RealESRGAN-general CPU x4 (no face repaint)", "avans06/Image_Face_Upscale_Restoration-GFPGAN-RestoreFormer-CodeFormer-GPEN", False,
        _sr_cpu("avans06/Image_Face_Upscale_Restoration-GFPGAN-RestoreFormer-CodeFormer-GPEN", 1400, 4)),
    ("RealESRGAN-general CPU x2 mirror", "kiracat/Image_Face_Upscale_Restoration-GFPGAN-RestoreFormer-CodeFormer-GPEN-SERVER-2", False,
        _sr_cpu("kiracat/Image_Face_Upscale_Restoration-GFPGAN-RestoreFormer-CodeFormer-GPEN-SERVER-2", 1400, 2)),
]
_cool = {"gpu": 0.0}

def run_chain(src, only=None):
    """Returns (out_path, link_name, notes). Tries links in order; GPU links skipped for 10 min after a quota error."""
    errs = []
    for name, space, gpu, fn in CHAIN:
        if only and only not in name: continue
        if gpu and time.time() < _cool["gpu"]:
            errs.append(f"{name}: skipped (quota cooldown)"); continue
        t = time.time()
        try:
            out = fn(src)
            if not out or not os.path.exists(out): raise RuntimeError("empty output")
            logging.info("CHAIN ok %s %.1fs", name, time.time() - t)
            return out, name, errs
        except Exception as e:
            m = str(e); drop(space)
            logging.warning("CHAIN fail %s %.1fs: %s", name, time.time() - t, m[:160])
            errs.append(f"{name}: {m[:80]}")
            if gpu and ("quota" in m.lower() or "zerogpu" in m.lower()):
                _cool["gpu"] = time.time() + 600
    raise RuntimeError("all links failed: " + " | ".join(errs))

import asyncio, tempfile, secrets, urllib.request
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, ContextTypes, filters
LOCK = asyncio.Semaphore(2)

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text("أهلاً! أرسل صورة (الأفضل كملف 'بدون ضغط') وأرجعها لك بجودة أعلى مع ترميم الوجوه.\nSend a photo and I'll enhance it and restore faces.")

async def handle(u: Update, c: ContextTypes.DEFAULT_TYPE):
    m = u.message
    f = m.photo[-1] if m.photo else m.document
    wait = await m.reply_text("⏳ جاري التحسين...")
    async with LOCK:
        with tempfile.TemporaryDirectory() as d:
            src = f"{d}/in.jpg"
            try:
                await (await c.bot.get_file(f.file_id)).download_to_drive(src)
                Image.open(src).convert("RGB").save(src, quality=97)
                out, name, errs = await asyncio.to_thread(run_chain, src)
                if not any(n == name and g for n, _, g, _ in CHAIN):
                    await m.reply_text('ℹ️ الخدمة السريعة مشغولة، استخدمت المسار الأبطأ (بحجم أصغر).')
                prev = f"{d}/prev.jpg"
                im = Image.open(out).convert("RGB")
                try:
                    im = prettify(im, Image.open(src)); logging.info("SKIN v5 applied (adaptive fair tone, skin-only)")
                except Exception: logging.exception("skin fail")
                out = f"{d}/final.png"; im.save(out); w, h = im.size
                s = min(1, 2560 / max(w, h)); im.resize((int(w*s), int(h*s))).save(prev, quality=92)
                await m.reply_photo(open(prev, "rb"), caption=f"✅ {w}x{h}")
                await m.reply_document(open(out, "rb"), filename="enhanced.png", caption="الملف الكامل بأعلى جودة")
            except Exception:
                logging.exception("fail")
                await m.reply_text("❌ تعذر التحسين الآن (ضغط على الخدمة). جرب بعد دقيقة.")
            finally:
                try: await wait.delete()
                except Exception: pass

def probe():
    """One-time startup check of every GPU link on a public sample face; results go to the log."""
    try:
        p = "/tmp/probe.jpg"
        urllib.request.urlretrieve("https://raw.githubusercontent.com/sczhou/CodeFormer/master/inputs/whole_imgs/00.jpg", p)
    except Exception as e:
        logging.warning("PROBE no sample: %s", e); return
    for n, sp, gpu, fn in CHAIN:
        t = time.time()
        try:
            o = fn(p); logging.info("PROBE OK %s %.1fs size=%s", n, time.time()-t, Image.open(o).size)
        except Exception as e:
            logging.warning("PROBE FAIL %s %.1fs %s", n, time.time()-t, str(e)[:120]); drop(sp)
            if gpu and ("quota" in str(e).lower() or "zerogpu" in str(e).lower()): break
        if not gpu: break

def main():
    import threading
    if os.environ.get("PROBE", "1") == "1": threading.Thread(target=probe, daemon=True).start()
    app = (ApplicationBuilder().token(os.environ["BOT_TOKEN"]).connect_timeout(30).read_timeout(60).write_timeout(120).pool_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(60).build())
    async def on_err(u, c): logging.warning('handler error: %s', c.error)
    app.add_error_handler(on_err)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle))
    app.run_polling(drop_pending_updates=False, bootstrap_retries=-1)
if __name__ == "__main__": main()
