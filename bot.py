import asyncio
import base64
import glob
import logging
import os
import re
import tempfile

import httpx
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("guard")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))          # حسابك عشان توصلك التنبيهات
CHANNEL_ID = int(os.environ.get("CHANNEL_ID", "0"))      # اختياري: يقتصر على قناة وحدة
THRESHOLD = float(os.environ.get("THRESHOLD", "0.5"))    # أقل = أحسّ (يحذف أكثر)

# كلمات ممنوعة (كلمة كاملة). زوّد عليها اللي تبيه.
BAD_WORDS = {
    "سكس", "نيك", "porn", "porno", "xxx", "nude", "nudes", "onlyfans",
}


def normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[\u064B-\u065F\u0640]", "", text)   # تشكيل وتطويل
    text = re.sub("[إأآ]", "ا", text)
    text = text.replace("ى", "ي").replace("ة", "ه")
    return text


def has_bad_word(text: str) -> bool:
    tokens = re.findall(r"\w+", normalize(text))
    return any(t in BAD_WORDS for t in tokens)


async def download(ctx: ContextTypes.DEFAULT_TYPE, file_id: str) -> bytes | None:
    try:
        f = await ctx.bot.get_file(file_id)
        return bytes(await f.download_as_bytearray())
    except TelegramError as e:  # مثلاً الملف أكبر من 20MB
        log.warning("download failed: %s", e)
        return None


async def extract_frames(video: bytes, count: int = 5) -> list[bytes]:
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "in.mp4")
        with open(src, "wb") as f:
            f.write(video)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-i", src,
            "-vf", "fps=1/2,scale=640:-2", "-frames:v", str(count),
            os.path.join(d, "f%02d.jpg"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        frames = []
        for p in sorted(glob.glob(os.path.join(d, "f*.jpg"))):
            with open(p, "rb") as f:
                frames.append(f.read())
        return frames


async def moderate(inputs: list[dict]) -> list[dict]:
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            "https://api.openai.com/v1/moderations",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={"model": "omni-moderation-latest", "input": inputs},
        )
        r.raise_for_status()
        return r.json()["results"]


def is_adult(result: dict) -> bool:
    s = result.get("category_scores", {})
    return max(s.get("sexual", 0), s.get("sexual/minors", 0)) >= THRESHOLD


def img_input(data: bytes, mime: str = "image/jpeg") -> dict:
    b64 = base64.b64encode(data).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


async def collect_inputs(msg, ctx) -> list[dict]:
    inputs: list[dict] = []

    text = msg.text or msg.caption or ""
    if text:
        inputs.append({"type": "text", "text": text})

    if msg.photo:
        data = await download(ctx, msg.photo[-1].file_id)
        if data:
            inputs.append(img_input(data))

    if msg.sticker:
        s = msg.sticker
        if not s.is_animated and not s.is_video:
            data = await download(ctx, s.file_id)
            if data:
                inputs.append(img_input(data, "image/webp"))
        elif s.thumbnail:
            data = await download(ctx, s.thumbnail.file_id)
            if data:
                inputs.append(img_input(data))

    media = msg.video or msg.animation or msg.video_note
    doc = msg.document
    if doc and doc.mime_type:
        if doc.mime_type.startswith("video/"):
            media = doc
        elif doc.mime_type.startswith("image/"):
            data = await download(ctx, doc.file_id)
            if data:
                inputs.append(img_input(data, doc.mime_type))

    if media:
        data = await download(ctx, media.file_id)
        frames = await extract_frames(data) if data else []
        if not frames and getattr(media, "thumbnail", None):   # فيديو كبير: نفحص الصورة المصغّرة
            thumb = await download(ctx, media.thumbnail.file_id)
            frames = [thumb] if thumb else []
        for fr in frames:
            inputs.append(img_input(fr))

    return inputs


async def handle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    if CHANNEL_ID and msg.chat_id != CHANNEL_ID:
        return

    reason = None
    text = msg.text or msg.caption or ""
    if text and has_bad_word(text):
        reason = "كلمة ممنوعة"
    else:
        try:
            inputs = await collect_inputs(msg, ctx)
            if inputs:
                results = await moderate(inputs)
                if any(is_adult(r) for r in results):
                    reason = "محتوى +18 (صورة/فيديو/نص)"
        except Exception:
            log.exception("moderation failed for message %s", msg.message_id)

    if not reason:
        return

    try:
        await msg.delete()
        log.info("deleted message %s: %s", msg.message_id, reason)
    except TelegramError as e:
        log.error("delete failed: %s", e)
        reason += " (فشل الحذف! تأكد من صلاحية حذف الرسائل)"

    if OWNER_ID:
        who = msg.author_signature or "غير معروف (فعّل توقيع المشرفين في القناة)"
        try:
            await ctx.bot.send_message(
                OWNER_ID, f"🚫 {reason}\nالمرسل: {who}\nرقم الرسالة: {msg.message_id}"
            )
        except TelegramError:
            log.warning("couldn't notify owner (did the owner press /start?)")


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.ChatType.CHANNEL, handle))  # يشمل الرسائل المعدّلة
    app.run_polling(allowed_updates=["channel_post", "edited_channel_post"])


if __name__ == "__main__":
    main()
