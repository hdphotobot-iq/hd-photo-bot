"""Lightweight Telegram webhook bot. Heavy lifting is done on a free public GPU Space (CodeFormer, ZeroGPU).
Env: BOT_TOKEN, PORT (set by host), RENDER_EXTERNAL_URL (set by Render) or WEBHOOK_URL."""
import os, asyncio, tempfile, logging, secrets
from PIL import Image
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, ContextTypes, filters
from gradio_client import Client, handle_file

logging.basicConfig(level=logging.INFO)
SPACE = "sczhou/CodeFormer"
LOCK = asyncio.Semaphore(2)
_client = None
def client():
    global _client
    if _client is None: _client = Client(SPACE, verbose=False, token=os.environ.get('HF_TOKEN'))
    return _client

FALLBACK = "avans06/Image_Face_Upscale_Restoration-GFPGAN-RestoreFormer-CodeFormer-GPEN"  # CPU Space, no GPU quota, slow
_fb = None
def run_fallback(src):
    global _fb
    from PIL import Image
    im = Image.open(src); w, h = im.size
    if max(w, h) > 700:  # CPU Space is slow: cap input
        s = 700 / max(w, h); im.resize((int(w*s), int(h*s))).save(src, quality=97)
    if _fb is None: _fb = Client(FALLBACK, verbose=False, token=os.environ.get("HF_TOKEN"))
    r = _fb.predict([{"image": handle_file(src)}], "CodeFormer.pth", "SRVGG, realesr-general-x4v3.pth", 4,
                    "retinaface_resnet50", 10, False, False, True, api_name="/inference")
    for it in r[0]:
        p = it["image"] if isinstance(it, dict) else it
        if p and not any(k in os.path.basename(p) for k in ("_cropped_faces", "_restored_faces", "_cmp")):
            return p
    raise RuntimeError("no output")

def run(src):
    """Returns (path, used_fallback)."""
    global _client
    last = None
    for _ in range(2):
        try:
            r = client().predict(handle_file(src), True, True, True, 4, 0.7, api_name="/inference")
            return (r[0] if isinstance(r[0], str) else r[0]["path"]), False
        except Exception as e:
            last = e; _client = None
            if "quota" in str(e).lower(): break
    logging.warning("primary failed: %s", str(last)[:200])
    return run_fallback(src), True

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text("أهلاً! أرسل صورة (الأفضل كملف 'بدون ضغط') وأرجعها لك بجودة أعلى مع ترميم الوجوه.\nSend a photo and I'll enhance it and restore faces.")

async def handle(u: Update, c: ContextTypes.DEFAULT_TYPE):
    m = u.message
    f = m.photo[-1] if m.photo else m.document
    wait = await m.reply_text("⏳ جاري التحسين...")
    slow = None
    async with LOCK:
        with tempfile.TemporaryDirectory() as d:
            src = f"{d}/in.jpg"
            try:
                await (await c.bot.get_file(f.file_id)).download_to_drive(src)
                Image.open(src).convert("RGB").save(src, quality=97)
                out, fb = await asyncio.to_thread(run, src)
                if fb: await m.reply_text('ℹ️ الخدمة السريعة مشغولة، استخدمت المسار الأبطأ (بحجم أصغر).')
                prev = f"{d}/prev.jpg"
                im = Image.open(out).convert("RGB"); w, h = im.size
                s = min(1, 2560 / max(w, h)); im.resize((int(w*s), int(h*s))).save(prev, quality=92)
                await m.reply_photo(open(prev, "rb"), caption=f"✅ {w}x{h}")
                await m.reply_document(open(out, "rb"), filename="enhanced.png", caption="الملف الكامل بأعلى جودة")
            except Exception:
                logging.exception("fail")
                await m.reply_text("❌ تعذر التحسين الآن (ضغط على الخدمة). جرب بعد دقيقة.")
            finally:
                try: await wait.delete()
                except Exception: pass

def main():
    app = (ApplicationBuilder().token(os.environ["BOT_TOKEN"]).connect_timeout(30).read_timeout(60).write_timeout(120).pool_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(60).build())
    async def on_err(u, c): logging.warning('handler error: %s', c.error)
    app.add_error_handler(on_err)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle))
    base = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if base:
        sec = os.environ.get("WEBHOOK_SECRET") or secrets.token_urlsafe(24)
        app.run_webhook(listen="0.0.0.0", port=int(os.environ.get("PORT", 10000)), url_path="tg",
                        webhook_url=base.rstrip("/") + "/tg", secret_token=sec, drop_pending_updates=False)
    else:
        app.run_polling(drop_pending_updates=False, bootstrap_retries=-1)
if __name__ == "__main__": main()
