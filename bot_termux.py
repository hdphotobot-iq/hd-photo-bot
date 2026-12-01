#!/usr/bin/env python3
"""Photo enhancer Telegram bot for Termux. Needs only: requests, Pillow. Env: BOT_TOKEN.
Uses free public Hugging Face Spaces (CodeFormer on GPU; CPU Space as fallback)."""
import os, io, sys, time, json, uuid, tempfile, traceback, threading
import requests
from PIL import Image

TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{TOKEN}"
FILE = f"https://api.telegram.org/file/bot{TOKEN}"
HF_TOKEN = os.environ.get("HF_TOKEN")
H = {"Authorization": f"Bearer {HF_TOKEN}"} if HF_TOKEN else {}
S = requests.Session()

def tg(method, **kw):
    for i in range(3):
        try:
            r = S.post(f"{API}/{method}", timeout=kw.pop("_t", 90), **kw)
            return r.json()
        except Exception as e:
            time.sleep(2)
    return {}

# ---- Gradio (Hugging Face Space) helper, plain HTTP ----
def gradio_call(host, fn_index_or_api, data_builder, src_path, timeout=300):
    base = f"https://{host}.hf.space"
    with open(src_path, "rb") as f:
        up = S.post(f"{base}/gradio_api/upload", files={"files": (os.path.basename(src_path), f)}, headers=H, timeout=120).json()[0]
    fileobj = {"path": up, "meta": {"_type": "gradio.FileData"}}
    sh = uuid.uuid4().hex[:11]
    cfg = S.get(f"{base}/config", headers=H, timeout=30).json()
    fi = [d["id"] for d in cfg["dependencies"] if "/" + str(d.get("api_name")) == fn_index_or_api][0]
    j = S.post(f"{base}/gradio_api/queue/join", json={"data": data_builder(fileobj), "fn_index": fi,
               "session_hash": sh}, headers=H, timeout=60)
    j.raise_for_status()
    t0 = time.time()
    with S.get(f"{base}/gradio_api/queue/data", params={"session_hash": sh}, headers=H, stream=True, timeout=timeout) as r:
        for line in r.iter_lines():
            if time.time() - t0 > timeout: raise TimeoutError()
            if not line or not line.startswith(b"data:"): continue
            m = json.loads(line[5:])
            if m.get("msg") == "process_completed":
                if not m.get("success"):
                    raise RuntimeError(str(m.get("output"))[:300])
                return base, m["output"]["data"]
    raise RuntimeError("no result")

def dl(base, fd, dst):
    url = fd.get("url") or f"{base}/gradio_api/file={fd['path']}"
    open(dst, "wb").write(S.get(url, headers=H, timeout=180).content)

def fast(src, dst):  # GPU, ~5 s, but has a daily quota
    base, out = gradio_call("sczhou-codeformer", "/inference",
        lambda f: [f, True, True, True, 4, 0.7], src, 180)
    dl(base, out[0], dst)

def slow(src, dst):  # CPU Space, ~1 min, no GPU quota
    im = Image.open(src); w, h = im.size
    if max(w, h) > 700:
        s = 700 / max(w, h); im.resize((int(w*s), int(h*s))).save(src, quality=97)
    base, out = gradio_call("avans06-image-face-upscale-restoration-gfpgan-re-05d4627", "/inference",
        lambda f: [[{"image": f}], "CodeFormer.pth", "SRVGG, realesr-general-x4v3.pth", 4,
                   "retinaface_resnet50", 10, False, False, True], src, 400)
    for it in out[0]:
        fd = it["image"]; name = os.path.basename(fd.get("orig_name") or fd["path"])
        if not any(k in name for k in ("_cropped_faces", "_restored_faces", "_cmp")):
            dl(base, fd, dst); return
    raise RuntimeError("no output")

def handle(msg):
    chat = msg["chat"]["id"]; mid = msg["message_id"]
    if "photo" in msg: fid = msg["photo"][-1]["file_id"]
    elif "document" in msg and msg["document"].get("mime_type", "").startswith("image/"): fid = msg["document"]["file_id"]
    elif (msg.get("text") or "").startswith("/start"):
        tg("sendMessage", data={"chat_id": chat, "text": "أهلاً! أرسل صورة (الأفضل كملف 'بدون ضغط') وأرجعها لك بجودة أعلى مع ترميم الوجوه."}); return
    else: return
    w = tg("sendMessage", data={"chat_id": chat, "text": "⏳ جاري التحسين...", "reply_to_message_id": mid})
    d = tempfile.mkdtemp(); src, dst = f"{d}/in.jpg", f"{d}/out.png"
    try:
        p = tg("getFile", data={"file_id": fid})["result"]["file_path"]
        Image.open(io.BytesIO(S.get(f"{FILE}/{p}", timeout=120).content)).convert("RGB").save(src, quality=97)
        try: fast(src, dst)
        except Exception as e:
            print("fast failed:", str(e)[:150]); tg("sendMessage", data={"chat_id": chat, "text": "ℹ️ الخدمة السريعة مشغولة، أستخدم المسار الأبطأ (دقيقة تقريباً)."}); slow(src, dst)
        im = Image.open(dst).convert("RGB"); W, Hh = im.size; s = min(1, 2560 / max(W, Hh))
        prev = f"{d}/prev.jpg"; im.resize((int(W*s), int(Hh*s))).save(prev, quality=92)
        tg("sendPhoto", data={"chat_id": chat, "caption": f"✅ {W}x{Hh}"}, files={"photo": open(prev, "rb")}, _t=180)
        tg("sendDocument", data={"chat_id": chat, "caption": "الملف الكامل بأعلى جودة"}, files={"document": ("enhanced.png", open(dst, "rb"))}, _t=300)
    except Exception:
        traceback.print_exc(); tg("sendMessage", data={"chat_id": chat, "text": "❌ تعذر التحسين الآن، جرب بعد دقيقة."})
    finally:
        if w.get("result"): tg("deleteMessage", data={"chat_id": chat, "message_id": w["result"]["message_id"]})

def main():
    print("bot running"); off = 0
    while True:
        try:
            r = S.get(f"{API}/getUpdates", params={"offset": off, "timeout": 30}, timeout=45).json()
            for u in r.get("result", []):
                off = u["update_id"] + 1
                if "message" in u: threading.Thread(target=handle, args=(u["message"],), daemon=True).start()
        except Exception as e:
            print("poll error", str(e)[:100]); time.sleep(5)
if __name__ == "__main__": main()
