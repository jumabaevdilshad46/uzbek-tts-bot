import asyncio
import io
import os
import tempfile
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
import edge_tts
from pypdf import PdfReader
import docx

BOT_TOKEN = os.environ.get("BOT_TOKEN")
PORT = int(os.environ.get("PORT", 10000))

user_settings = {}

VOICES = {
    "madina": ("uz-UZ-MadinaNeural", "👩 Madina (Ayol)"),
    "sardor": ("uz-UZ-SardorNeural", "👨 Sardor (Erkak)"),
}

SPEEDS = {
    "+0%": "1x (Oddiy)",
    "+20%": "1.2x (Tezroq)",
    "+40%": "1.4x (Juda tez)",
}


def get_cfg(uid: int):
    if uid not in user_settings:
        user_settings[uid] = {"voice": "madina", "rate": "+0%"}
    return user_settings[uid]


def settings_kb(uid: int) -> InlineKeyboardMarkup:
    cfg = get_cfg(uid)
    v_btns = [
        InlineKeyboardButton(
            text=("✅ " if cfg["voice"] == k else "") + label,
            callback_data=f"voice:{k}",
        )
        for k, (_, label) in VOICES.items()
    ]
    s_btns = [
        InlineKeyboardButton(
            text=("✅ " if cfg["rate"] == k else "") + label,
            callback_data=f"rate:{k}",
        )
        for k, label in SPEEDS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=[v_btns, s_btns])


def split_text(text: str, max_len: int = 4500) -> list[str]:
    text = " ".join(text.split())
    chunks = []
    while len(text) > max_len:
        cut = text.rfind(".", 0, max_len)
        if cut == -1 or cut < max_len // 2:
            cut = text.rfind(" ", 0, max_len)
        if cut == -1:
            cut = max_len
        chunks.append(text[: cut + 1].strip())
        text = text[cut + 1 :].strip()
    if text:
        chunks.append(text)
    return chunks


def extract_text_from_file(file_bytes: bytes, filename: str) -> str:
    name = filename.lower()
    if name.endswith(".txt"):
        return file_bytes.decode("utf-8", errors="ignore")
    if name.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(file_bytes))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    if name.endswith(".docx"):
        doc = docx.Document(io.BytesIO(file_bytes))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip())
    return ""


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "🎙️ <b>Assalomu alaykum!</b>\n\n"
        "Menga istalgan <b>matn</b> yoki <b>PDF / Word (.docx) / TXT</b> fayl yuboring — "
        "uni ravon o'zbek tilida MP3 audio qilib beraman.\n\n"
        "Ovoz va tezlikni pastdan tanlang:",
        parse_mode="HTML",
        reply_markup=settings_kb(message.from_user.id),
    )


@dp.callback_query(F.data.startswith("voice:"))
async def cb_voice(cb: types.CallbackQuery):
    v = cb.data.split(":", 1)[1]
    if v in VOICES:
        get_cfg(cb.from_user.id)["voice"] = v
    await cb.message.edit_reply_markup(reply_markup=settings_kb(cb.from_user.id))
    await cb.answer("Ovoz o'zgartirildi!")


@dp.callback_query(F.data.startswith("rate:"))
async def cb_rate(cb: types.CallbackQuery):
    r = cb.data.split(":", 1)[1]
    if r in SPEEDS:
        get_cfg(cb.from_user.id)["rate"] = r
    await cb.message.edit_reply_markup(reply_markup=settings_kb(cb.from_user.id))
    await cb.answer("Tezlik o'zgartirildi!")


async def process_and_send_audio(message: types.Message, text: str, title: str = "Mavzu"):
    text = text.strip()
    if not text:
        await message.answer("❌ Fayl yoki matn ichidan o'qish uchun matn topilmadi.")
        return

    cfg = get_cfg(message.from_user.id)
    voice_id = VOICES[cfg["voice"]][0]
    rate = cfg["rate"]
    chunks = split_text(text)

    status = await message.answer(
        f"⏳ Audio tayyorlanmoqda... ({len(chunks)} ta qism)"
    )

    try:
        for idx, chunk in enumerate(chunks, 1):
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp_path = tmp.name
            try:
                communicate = edge_tts.Communicate(chunk, voice=voice_id, rate=rate)
                await communicate.save(tmp_path)
                part_title = f"{title} ({idx}/{len(chunks)})" if len(chunks) > 1 else title
                await message.answer_audio(
                    audio=FSInputFile(tmp_path, filename=f"{part_title}.mp3"),
                    title=part_title,
                    performer="O'zbekcha Audio Bot",
                )
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
        await status.delete()
    except Exception as e:
        await status.edit_text(f"⚠️ Xatolik yuz berdi: {e}")


@dp.message(F.text)
async def handle_text(message: types.Message):
    await process_and_send_audio(message, message.text, title="Matn_audio")


@dp.message(F.document)
async def handle_doc(message: types.Message):
    doc = message.document
    fname = doc.file_name or "fayl"
    if not fname.lower().endswith((".pdf", ".docx", ".txt")):
        await message.answer("📄 Faqat <b>PDF, Word (.docx)</b> yoki <b>TXT</b> fayllarni yuboring.", parse_mode="HTML")
        return

    wait = await message.answer("📥 Fayl o'qilmoqda...")
    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    text = extract_text_from_file(buf.getvalue(), fname)
    await wait.delete()

    base_title = os.path.splitext(fname)[0][:40]
    await process_and_send_audio(message, text, title=base_title)


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", lambda req: web.Response(text="TTS Bot ishlayapti!"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable topilmadi!")
    await start_health_server()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
    
