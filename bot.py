import asyncio, json, os, shutil, subprocess, tempfile, textwrap, uuid
from pathlib import Path

import edge_tts
import requests
from anthropic import Anthropic
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

BOT_TOKEN = os.environ["BOT_TOKEN"]
PIXABAY_KEY = os.environ["PIXABAY_API_KEY"]
OWNER_ID = int(os.environ["OWNER_ID"])
VOICES = {"erkak": "uz-UZ-SardorNeural", "ayol": "uz-UZ-MadinaNeural"}
MUSIC = Path("music.audio")
SAVED = Path(tempfile.gettempdir()) / "shorts"
SAVED.mkdir(exist_ok=True)
pending = {}  # YouTube'ga yuklanishi mumkin bo'lgan videolar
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


def stamp(t):
    ms = int(t * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def write_subs(text, seconds, path):
    chunks = textwrap.wrap(text, 28) or [" "]
    total = sum(len(c) for c in chunks)
    t, blocks = 0.0, []
    for n, c in enumerate(chunks, 1):
        end = t + seconds * len(c) / total
        blocks.append(f"{n}\n{stamp(t)} --> {stamp(end)}\n{c}\n")
        t = end
    path.write_text("\n".join(blocks), encoding="utf-8")


def make_video(topic, folder, voice):
    script = write_script(topic)
    parts = []
    for i, scene in enumerate(script["scenes"]):
        audio, clip, part = folder / f"{i}.mp3", folder / f"{i}_src.mp4", folder / f"{i}.mp4"
        edge_tts.Communicate(scene["text"], voice).save_sync(str(audio))
        find_clip(scene["query"], clip)
        seconds, subs = duration(audio), folder / f"{i}.srt"
        write_subs(scene["text"], seconds, subs)
        style = "FontName=DejaVu Sans,FontSize=14,Bold=1,Outline=2,Alignment=2,MarginV=70"
        ffmpeg("-stream_loop", "-1", "-i", clip, "-i", audio,
               "-t", seconds,
               "-map", "0:v", "-map", "1:a",
               "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,fps=30,"
                      f"subtitles={subs}:force_style='{style}'",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "27", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-ar", "44100", "-ac", "2", part)
        parts.append(part)
    listing = folder / "list.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    result = folder / "short.mp4"
    ffmpeg("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", result)
    if MUSIC.exists():
        mixed = folder / "mixed.mp4"
        ffmpeg("-i", result, "-stream_loop", "-1", "-i", MUSIC,
               "-filter_complex",
               "[1:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
               "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest", mixed)
        result = mixed
    return result, script


def check(r, step):
    if r.ok:
        return
    try:
        err = r.json()["error"]
        if isinstance(err, str):  # token xatosi
            reason = f"{err}: {r.json().get('error_description', '')}"
        else:
            reason = f"{(err.get('errors') or [{}])[0].get('reason', '')}: {err.get('message', '')}"
    except (ValueError, KeyError):
        reason = r.text[:200]
    raise RuntimeError(f"{step} xatosi {r.status_code}. {reason}"[:500])


def clean(text, limit):
    # YouTube sarlavha va tavsifda < > belgilarini qabul qilmaydi
    return text.replace("<", "").replace(">", "")[:limit]


def upload_youtube(path, script):
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": os.environ["YT_CLIENT_ID"].strip(),
        "client_secret": os.environ["YT_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["YT_REFRESH_TOKEN"].strip(),
        "grant_type": "refresh_token",
    })
    check(r, "Token")
    body = {
        "snippet": {"title": clean(script["title"], 100),
                    "description": clean(script["description"], 4000) + "\n\n#shorts\nVideo: Pixabay"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": True},
    }
    r2 = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={"Authorization": f"Bearer {r.json()['access_token']}",
                 "X-Upload-Content-Type": "video/mp4"},
        json=body, timeout=30)
    check(r2, "Yuklashni boshlash")
    with open(path, "rb") as f:
        r3 = requests.put(r2.headers["Location"], data=f,
                          headers={"Content-Type": "video/mp4"}, timeout=600)
    check(r3, "Video yuborish")
    return r3.json()["id"]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(f"Mavzu yozing, Shorts yasab beraman.\n/ovoz - ovoz tanlash\n"
        f"Musiqa: MP3 yuboring (/musiqasiz - o'chirish)\nSizning ID: {uid}")


async def choose_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    keys = [[InlineKeyboardButton("👨 Erkak", callback_data="v:erkak"),
             InlineKeyboardButton("👩 Ayol", callback_data="v:ayol")]]
    await update.message.reply_text("Ovozni tanlang:", reply_markup=InlineKeyboardMarkup(keys))


async def set_music(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    file = await (update.message.audio or update.message.voice).get_file()
    await file.download_to_drive(MUSIC)
    await update.message.reply_text("🎵 Fon musiqasi saqlandi.")


async def no_music(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    MUSIC.unlink(missing_ok=True)
    await update.message.reply_text("Musiqa o'chirildi.")


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != OWNER_ID:
        return
    await q.answer()
    kind, value = q.data.split(":", 1)
    if kind == "v":
        context.user_data["voice"] = VOICES[value]
        await q.edit_message_text(f"✅ Ovoz: {value}")
        return
    item = pending.pop(value, None)
    if not item:
        await q.message.reply_text("Bu video yuklangan yoki server qayta ishga tushgan.")
        return
    await q.message.reply_text("⏫ YouTube'ga yuklanyapti...")
    try:
        vid = await asyncio.to_thread(upload_youtube, *item)
        await q.message.reply_text(f"✅ Yuklandi (private): https://youtu.be/{vid}")
    except KeyError as e:
        pending[value] = item
        await q.message.reply_text(f"Railway Variables'da {e} yo'q.")
    except Exception as e:
        pending[value] = item
        print(repr(e))
        await q.message.reply_text(f"❌ YouTube'ga yuklanmadi.\n{e if isinstance(e, RuntimeError) else type(e).__name__}")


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
                voice = context.user_data.get("voice", VOICES["erkak"])
                video, script = await asyncio.to_thread(make_video, update.message.text, Path(tmp), voice)
                key = uuid.uuid4().hex[:12]
                saved = SAVED / f"{key}.mp4"
                shutil.copy(video, saved)
                pending[key] = (saved, script)
                keys = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📤 YouTube'ga yuklash", callback_data=f"y:{key}")]])
                caption = f"{script['title']}\n\n{script['description']}\n\nVideo: Pixabay"
                with video.open("rb") as f:
                    await update.message.reply_video(f, caption=caption[:1024], reply_markup=keys,
                                                     write_timeout=300)
        except Exception as e:
            print(repr(e))
            await update.message.reply_text(f"❌ Xato: {type(e).__name__}. Railway loglarini ko'ring.")


def main():
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("ovoz", choose_voice))
    app.add_handler(CommandHandler("musiqasiz", no_music))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.AUDIO | filters.VOICE, set_music))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, topic))
    app.run_polling()


if __name__ == "__main__":
    main()

    
    
