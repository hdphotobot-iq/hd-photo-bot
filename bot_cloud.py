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
    if _client is None: _client = Client(SPACE, verbose=False)
    return _client

def run(src):
    global _client
    last = None
    for _ in range(3):
        try:
            r = client().predict(handle_file(src), True, True, True, 4, 0.7, api_name="/inference")
            return r[0] if isinstance(r[0], str) else r[0]["path"]
        except Exception as e:
            last = e; _client = None
    raise last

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
                out = await asyncio.to_thread(run, src)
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
    app = ApplicationBuilder().token(os.environ["BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle))
    base = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if base:
        sec = os.environ.get("WEBHOOK_SECRET") or secrets.token_urlsafe(24)
        app.run_webhook(listen="0.0.0.0", port=int(os.environ.get("PORT", 10000)), url_path="tg",
                        webhook_url=base.rstrip("/") + "/tg", secret_token=sec, drop_pending_updates=False)
    else:
        app.run_polling(drop_pending_updates=True)
if __name__ == "__main__": main()
