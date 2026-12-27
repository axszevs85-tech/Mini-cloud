import asyncio, json, os, subprocess, tempfile
from pathlib import Path

import edge_tts
import requests
from anthropic import Anthropic
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.environ["BOT_TOKEN"]
PIXABAY_KEY = os.environ["PIXABAY_API_KEY"]
OWNER_ID = int(os.environ["OWNER_ID"])
VOICE = "uz-UZ-SardorNeural"  # ayol ovozi: uz-UZ-MadinaNeural
claude = Anthropic()  # ANTHROPIC_API_KEY
lock = asyncio.Lock()


def write_script(topic):
    prompt = (
        f"YouTube Shorts uchun o'zbek (lotin) tilida 30-40 soniyalik ssenariy yoz. Mavzu: {topic}\n"
        'Faqat JSON qaytar: {"title": "...", "description": "...", '
        '"scenes": [{"text": "diktor matni", "query": "english stock video keywords"}]}\n'
        "5 ta sahna, birinchisi diqqatni tortsin."
    )
    msg = claude.messages.create(
        model="claude-haiku-5-5",
        max_tokens=3000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(b.text for b in msg.content if b.type == "text")
    return json.loads(text[text.find("{"): text.rfind("}") + 1])


def find_clip(query, path):
    for q in (query, "nature"):
        r = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_KEY, "q": q[:100], "per_page": 3, "safesearch": "true"},
            timeout=30,
        )
        if not r.ok:  # URL ichida kalit bor, shuning uchun logga chiqarmaymiz
            raise RuntimeError(f"Pixabay xatosi: {r.status_code}")
        hits = r.json()["hits"]
        if hits:
            sizes = hits[0]["videos"]
            best = sizes["medium"] if sizes["medium"]["url"] else sizes["small"]
            data = requests.get(best["url"], timeout=120)
            data.raise_for_status()
            path.write_bytes(data.content)
            return
    raise RuntimeError("Pixabay'dan video topilmadi")


def duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]
    )
    return float(out)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)


def make_video(topic, folder):
    script = write_script(topic)
    parts = []
    for i, scene in enumerate(script["scenes"]):
        audio, clip, part = folder / f"{i}.mp3", folder / f"{i}_src.mp4", folder / f"{i}.mp4"
        edge_tts.Communicate(scene["text"], VOICE).save_sync(str(audio))
        find_clip(scene["query"], clip)
        ffmpeg("-stream_loop", "-1", "-i", clip, "-i", audio,
               "-t", duration(audio),
               "-map", "0:v", "-map", "1:a",
               "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,fps=30",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "27", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-ar", "44100", "-ac", "2", part)
        parts.append(part)
    listing = folder / "list.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    result = folder / "short.mp4"
    ffmpeg("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", result)
    return result, script


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(f"Mavzu yozing, Shorts yasab beraman.\nSizning ID: {uid}")


async def topic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if lock.locked():
        await update.message.reply_text("Oldingi video tayyorlanyapti, kuting.")
        return
    async with lock:
        await update.message.reply_text("⏳ Video tayyorlanyapti (1-3 daqiqa)...")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                video, script = await asyncio.to_thread(make_video, update.message.text, Path(tmp))
                caption = f"{script['title']}\n\n{script['description']}\n\nVideo: Pixabay"
                with video.open("rb") as f:
                    await update.message.reply_video(f, caption=caption[:1024], write_timeout=300)
        except Exception as e:
            print(repr(e))
            await update.message.reply_text(f"❌ Xato: {type(e).__name__}. Railway loglarini ko'ring.")


def main():
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, topic))
    app.run_polling()


if __name__ == "__main__":
    main()
    
