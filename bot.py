import asyncio
import io
import json
import os
import re
import tempfile
import time
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
import edge_tts
from pypdf import PdfReader
import docx
from google import genai
from google.genai import types as gtypes

BOT_TOKEN = os.environ.get("BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
PORT = int(os.environ.get("PORT", 10000))
MODEL_NAME = "gemini-3.5-flash-lite"
# 24ms silent MPEG-2 Layer 3 frame (24kHz, 48kbps, mono — matches edge-tts)
SILENT_MP3_FRAME = b"\xff\xf3\x60\xc0" + b"\x00" * 140
PAUSE_4_SEC = SILENT_MP3_FRAME * 170

VOICES = {
    "uz": {"female": "uz-UZ-MadinaNeural", "male": "uz-UZ-SardorNeural"},
    "ru": {"female": "ru-RU-SvetlanaNeural", "male": "ru-RU-DmitryNeural"},
    "en": {"female": "en-US-JennyNeural", "male": "en-US-GuyNeural"},
}

SPEEDS = {"+0%": "1x", "+20%": "1.2x", "+40%": "1.4x"}
LANGS = {"auto": "🌍 Avto", "uz": "🇺🇿 UZ", "ru": "🇷🇺 RU", "en": "🇬🇧 EN"}
SR_DAYS = [1, 3, 7, 14]

user_settings = {}
user_topics = {}       # uid -> list of {id, title, text, created_at, sent_days}
feynman_waiting = {}   # uid -> topic_id

genai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def get_cfg(uid: int) -> dict:
    if uid not in user_settings:
        user_settings[uid] = {
            "gender": "female",
            "rate": "+0%",
            "fmt": "mp3",
            "lang": "auto",
            "clean": True,
        }
    return user_settings[uid]


def settings_kb(uid: int) -> InlineKeyboardMarkup:
    c = get_cfg(uid)
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=("✅ " if c["gender"] == "female" else "") + "👩 Madina",
                callback_data="set:gender:female",
            ),
            InlineKeyboardButton(
                text=("✅ " if c["gender"] == "male" else "") + "👨 Sardor",
                callback_data="set:gender:male",
            ),
        ],
        [
            InlineKeyboardButton(
                text=("✅ " if c["rate"] == k else "") + v,
                callback_data=f"set:rate:{k}",
            )
            for k, v in SPEEDS.items()
        ],
        [
            InlineKeyboardButton(
                text=("✅ " if c["fmt"] == "mp3" else "") + "🎵 MP3",
                callback_data="set:fmt:mp3",
            ),
            InlineKeyboardButton(
                text=("✅ " if c["fmt"] == "voice" else "") + "🎙️ Voice",
                callback_data="set:fmt:voice",
            ),
            InlineKeyboardButton(
                text=f"🧹 Tozalash: {'✅' if c['clean'] else '❌'}",
                callback_data="set:clean:toggle",
            ),
        ],
        [
            InlineKeyboardButton(
                text=("✅ " if c["lang"] == k else "") + v,
                callback_data=f"set:lang:{k}",
            )
            for k, v in LANGS.items()
        ],
    ])


def topic_actions_kb(topic_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔊 To'liq o'qib berish", callback_data=f"act:read:{topic_id}")],
        [
            InlineKeyboardButton(text="🎙️ Podkast (2 kishi)", callback_data=f"act:podcast:{topic_id}"),
            InlineKeyboardButton(text="⚡ Pareto 80/20", callback_data=f"act:pareto:{topic_id}"),
        ],
        [
            InlineKeyboardButton(text="🧠 Active Recall + Quiz", callback_data=f"act:recall:{topic_id}"),
            InlineKeyboardButton(text="🗣️ Feynman tekshiruv", callback_data=f"act:feynman:{topic_id}"),
        ],
    ])


def smart_clean_text(text: str) -> str:
    text = re.sub(r"-\s*\n\s*", "", text)
    text = re.sub(r"(?m)^\s*\d{1,4}\s*$", "", text)
    abbr = {
        r"\bva h\.k\.": "va hokazo",
        r"\bva b\.": "va boshqalar",
        r"\bsh\.k\.": "shu kabi",
        r"\bmas\.": "masalan",
        r"\bYaIM\b": "Yalpi ichki mahsulot",
        r"\bITTKI\b": "Ilmiy tadqiqot va tajriba konstruktorlik ishlari",
        r"\bO'zR\b": "O'zbekiston Respublikasi",
    }
    for pat, rep in abbr.items():
        text = re.sub(pat, rep, text)
    text = re.sub(r"[#*_~`•▪►■□●○◆◇]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def detect_lang(text: str) -> str:
    sample = text[:800]
    cyr = len(re.findall(r"[а-яА-ЯёЁ]", sample))
    lat = len(re.findall(r"[a-zA-Z]", sample))
    if cyr > lat and cyr > 15:
        if any(ch in sample.lower() for ch in ("ў", "қ", "ғ", "ҳ")):
            return "uz"
        return "ru"
    uz_markers = re.findall(
        r"\b(va|uchun|bilan|ham|bo'lib|qilish|kerak|orqali|tizimi|rivojlanish|iqtisodiy|boshqarish)\b|o'|g'|oʻ|gʻ",
        sample.lower(),
    )
    if len(uz_markers) >= 2:
        return "uz"
    if lat > 20:
        return "en"
    return "uz"


def split_text(text: str, max_len: int = 4200) -> list[str]:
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
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    if name.endswith(".docx"):
        d = docx.Document(io.BytesIO(file_bytes))
        return "\n".join(p.text for p in d.paragraphs if p.text.strip())
    return ""


async def tts_to_bytes(text: str, voice: str, rate: str = "+0%") -> bytes:
    buf = io.BytesIO()
    comm = edge_tts.Communicate(text, voice=voice, rate=rate)
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    return buf.getvalue()


async def send_audio_bytes(message: types.Message, audio_bytes: bytes, title: str, fmt: str = "mp3"):
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name
    try:
        file_obj = FSInputFile(tmp_path, filename=f"{title}.mp3")
        if fmt == "voice":
            try:
                await message.answer_voice(voice=file_obj, caption=f"🎙️ {title}")
                return
            except Exception:
                pass
        await message.answer_audio(audio=file_obj, title=title, performer="AI Repetitor Bot")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


async def ask_gemini(prompt: str, extra_parts: list = None) -> str:
    if not genai_client:
        raise RuntimeError("GEMINI_API_KEY ulanmagan! Render.com -> Environment bo'limiga GEMINI_API_KEY qo'shing.")
    contents = [prompt] + (extra_parts or [])
    resp = await asyncio.to_thread(
        genai_client.models.generate_content,
        model=MODEL_NAME,
        contents=contents,
    )
    return (resp.text or "").strip()


def parse_json_block(raw: str):
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    return json.loads(cleaned)


def save_topic(uid: int, title: str, text: str) -> dict:
    topics = user_topics.setdefault(uid, [])
    tid = int(time.time() * 1000) % 10_000_000
    item = {
        "id": tid,
        "title": title[:40],
        "text": text,
        "created_at": time.time(),
        "sent_days": [],
    }
    topics.append(item)
    if len(topics) > 20:
        topics.pop(0)
    return item


def find_topic(uid: int, tid: int):
    for t in user_topics.get(uid, []):
        if t["id"] == tid:
            return t
    return None


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "🎓 <b>Assalomu alaykum! Shaxsiy AI-Repetitor botingiz tayyor.</b>\n\n"
        "Menga <b>matn</b> yoki <b>PDF / Word (.docx) / TXT</b> fayl yuboring — "
        "undan quyidagilarni tayyorlab beraman:\n"
        "• 🔊 To'liq ravon audio (UZ / RU / EN)\n"
        "• 🎙️ 2 kishilik podkast (Madina + Sardor)\n"
        "• ⚡ Pareto 80/20 qisqa konspekt\n"
        "• 🧠 Active Recall (Audio savol-javob + Quiz test)\n"
        "• 🗣️ Feynman usuli (ovozli javobingizni tekshirish)\n"
        "• 📅 1–3–7–14 kunlik interval takrorlash (/takrorlash)\n\n"
        "Sozlamalarni pastdan tanlang:",
        parse_mode="HTML",
        reply_markup=settings_kb(message.from_user.id),
    )


@dp.message(Command("takrorlash"))
async def cmd_review(message: types.Message):
    topics = user_topics.get(message.from_user.id, [])
    if not topics:
        await message.answer("📅 Hozircha saqlangan mavzular yo'q. Matn yoki fayl yuboring — avtomatik ro'yxatga qo'shaman.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📘 {t['title']}", callback_data=f"open:{t['id']}")]
        for t in reversed(topics[-10:])
    ])
    await message.answer("📅 <b>Saqlangan mavzularingiz</b> (takrorlash uchun tanlang):", parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("set:"))
async def cb_settings(cb: types.CallbackQuery):
    _, key, val = cb.data.split(":", 2)
    cfg = get_cfg(cb.from_user.id)
    if key == "clean":
        cfg["clean"] = not cfg["clean"]
    else:
        cfg[key] = val
    await cb.message.edit_reply_markup(reply_markup=settings_kb(cb.from_user.id))
    await cb.answer("Saqlandi ✅")


@dp.callback_query(F.data.startswith("open:"))
async def cb_open_topic(cb: types.CallbackQuery):
    tid = int(cb.data.split(":")[1])
    t = find_topic(cb.from_user.id, tid)
    if not t:
        await cb.answer("Mavzu topilmadi (server qayta yongan bo'lishi mumkin).", show_alert=True)
        return
    await cb.message.answer(
        f"📘 <b>{t['title']}</b>\nQaysi usulda o'zlashtiramiz?",
        parse_mode="HTML",
        reply_markup=topic_actions_kb(t["id"]),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("act:"))
async def cb_action(cb: types.CallbackQuery):
    _, action, tid_str = cb.data.split(":")
    uid = cb.from_user.id
    t = find_topic(uid, int(tid_str))
    if not t:
        await cb.answer("Mavzu topilmadi — iltimos fayl yoki matnni qayta yuboring.", show_alert=True)
        return
    await cb.answer()

    cfg = get_cfg(uid)
    text = t["text"]
    title = t["title"]

    if action == "read":
        lang = detect_lang(text) if cfg["lang"] == "auto" else cfg["lang"]
        voice_id = VOICES[lang][cfg["gender"]]
        chunks = split_text(text)
        st = await cb.message.answer(f"⏳ Audio tayyorlanmoqda... ({len(chunks)} qism, til: {lang.upper()})")
        try:
            for idx, ch in enumerate(chunks, 1):
                audio = await tts_to_bytes(ch, voice_id, cfg["rate"])
                part_title = f"{title} ({idx}/{len(chunks)})" if len(chunks) > 1 else title
                await send_audio_bytes(cb.message, audio, part_title, cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Xatolik: {e}")

    elif action == "podcast":
        st = await cb.message.answer("🎙️ Madina va Sardor podkast ssenariysini yozmoqda...")
        try:
            prompt = (
                "Quyidagi o'quv matni asosida O'zbek tilida juda jonli, tushunarli va esda qolarli "
                "podkast suhbati tuz. Ikki boshlovchi bor: Madina (qiziqarli savollar beradi, misol so'raydi) "
                "va Sardor (sodda, ravon va chuqur tushuntiradi). 10-14 ta replika bo'lsin.\n"
                "Faqat JSON massiv qaytar: [{\"speaker\":\"madina\",\"text\":\"...\"}, {\"speaker\":\"sardor\",\"text\":\"...\"}]\n\n"
                f"MATN:\n{text[:14000]}"
            )
            raw = await ask_gemini(prompt)
            dialogue = parse_json_block(raw)
            await st.edit_text("🎧 Podkast ovozlashtirilmoqda...")
            combined = bytearray()
            for turn in dialogue:
                spk = "female" if str(turn.get("speaker", "")).lower().startswith("m") else "male"
                line = str(turn.get("text", "")).strip()
                if not line:
                    continue
                part_mp3 = await tts_to_bytes(line, VOICES["uz"][spk], cfg["rate"])
                combined.extend(part_mp3)
                combined.extend(SILENT_MP3_FRAME * 18)
            await send_audio_bytes(cb.message, bytes(combined), f"Podkast - {title}", cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Podkast xatoligi: {e}")

    elif action == "pareto":
        st = await cb.message.answer("⚡ Pareto 80/20 mag'zi ajratilmoqda...")
        try:
            prompt = (
                "Pareto 80/20 qoidasiga ko'ra quyidagi matnning eng muhim 20% mag'zini ajrat. "
                "O'zbek tilida 2 daqiqada eshitishga qulay, ravon va aniq konspekt yoz (180-280 so'z, "
                "belgilar va yulduzchalarsiz, tabiiy nutq uslubida).\n\n"
                f"MATN:\n{text[:15000]}"
            )
            summary = await ask_gemini(prompt)
            await cb.message.answer(f"⚡ <b>Pareto 80/20 — {title}</b>\n\n{summary}", parse_mode="HTML")
            audio = await tts_to_bytes(summary, VOICES["uz"][cfg["gender"]], cfg["rate"])
            await send_audio_bytes(cb.message, audio, f"Pareto - {title}", cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Pareto xatoligi: {e}")

    elif action == "recall":
        st = await cb.message.answer("🧠 Active Recall audio-test va Quiz tuzilmoqda...")
        try:
            prompt = (
                "Quyidagi matndan imtihon va mustahkamlash uchun 5 ta eng muhim savol tuz (O'zbek tilida). "
                "Faqat JSON obyekt qaytar:\n"
                "{\"audio_qa\": [{\"q\": \"savol\", \"a\": \"qisqa aniq javob\"}], "
                "\"quiz\": [{\"q\": \"savol (250 belgigacha)\", \"options\": [\"A\", \"B\", \"C\", \"D\"], "
                "\"correct\": 0, \"exp\": \"qisqa izoh (180 belgigacha)\"}]}\n\n"
                f"MATN:\n{text[:14000]}"
            )
            data = parse_json_block(await ask_gemini(prompt))
            qa_list = data.get("audio_qa", [])
            quiz_list = data.get("quiz", [])

            if qa_list:
                await st.edit_text("🎧 Audio savol-javob (4 soniya pauza bilan) yozilmoqda...")
                combined = bytearray()
                for idx, item in enumerate(qa_list, 1):
                    q_mp3 = await tts_to_bytes(f"{idx}-savol. {item['q']}", VOICES["uz"]["female"], cfg["rate"])
                    a_mp3 = await tts_to_bytes(f"To'g'ri javob: {item['a']}", VOICES["uz"]["male"], cfg["rate"])
                    combined.extend(q_mp3)
                    combined.extend(PAUSE_4_SEC)
                    combined.extend(a_mp3)
                    combined.extend(SILENT_MP3_FRAME * 40)
                await send_audio_bytes(cb.message, bytes(combined), f"Active Recall - {title}", cfg["fmt"])

            for q in quiz_list[:5]:
                opts = [str(o)[:95] for o in q.get("options", [])[:4]]
                if len(opts) >= 2:
                    corr = int(q.get("correct", 0))
                    corr = corr if 0 <= corr < len(opts) else 0
                    await cb.message.answer_poll(
                        question=str(q.get("q", ""))[:290],
                        options=opts,
                        type="quiz",
                        correct_option_id=corr,
                        explanation=str(q.get("exp", ""))[:195] or None,
                        is_anonymous=False,
                    )
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Active Recall xatoligi: {e}")

    elif action == "feynman":
        feynman_waiting[uid] = t["id"]
        await cb.message.answer(
            f"🗣️ <b>Feynman usuli — {title}</b>\n\n"
            "Mavzuni tushunganingizcha o'z so'zingiz bilan <b>ovozli xabar (Voice)</b> qilib gapirib bering. "
            "Men eshitib, qaysi muhim joylarni to'g'ri aytganingizni va nimalarni unutganingizni ko'rsatib beraman!",
            parse_mode="HTML",
        )


@dp.message(F.voice)
async def handle_voice_feynman(message: types.Message):
    uid = message.from_user.id
    tid = feynman_waiting.get(uid)
    t = find_topic(uid, tid) if tid else (user_topics.get(uid, [None])[-1])
    if not t:
        await message.answer("🗣️ Avval biror mavzu (matn yoki fayl) yuboring, so'ng Feynman usulida gapirib bering.")
        return

    st = await message.answer("👂 Ovozli javobingiz tahlil qilinmoqda...")
    try:
        buf = io.BytesIO()
        await bot.download(message.voice, destination=buf)
        audio_part = gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="audio/ogg")
        prompt = (
            "Foydalanuvchi Feynman usuli bo'yicha quyidagi mavzuni ovozli xabarda o'z so'zi bilan tushuntirdi. "
            "Ovozni diqqat bilan tingla va asl matn bilan solishtirib O'zbek tilida qisqa, foydali baho ber:\n"
            "1) ✅ To'g'ri va yaxshi tushuntirilgan joylar\n"
            "2) ⚠️ Unutilgan muhim fikrlar\n"
            "3) ❌ Xato yoki noaniq joylar (agar bo'lsa)\n"
            "4) 📊 O'zlashtirish darajasi (100% dan)\n\n"
            f"ASL MAVZU ({t['title']}):\n{t['text'][:12000]}"
        )
        feedback = await ask_gemini(prompt, extra_parts=[audio_part])
        feynman_waiting.pop(uid, None)
        await st.edit_text(f"🗣️ <b>Feynman tahlili — {t['title']}</b>\n\n{feedback}", parse_mode="HTML")
    except Exception as e:
        await st.edit_text(f"⚠️ Feynman tahlilida xatolik: {e}")


@dp.message(F.text)
async def handle_text(message: types.Message):
    if message.text.startswith("/"):
        return
    cfg = get_cfg(message.from_user.id)
    txt = smart_clean_text(message.text) if cfg["clean"] else message.text.strip()
    if len(txt) < 3:
        return
    title = txt[:35].strip() + ("..." if len(txt) > 35 else "")
    topic = save_topic(message.from_user.id, title, txt)
    await message.answer(
        f"✅ <b>Matn qabul qilindi</b> ({len(txt)} belgi)\n"
        "📅 Interval takrorlashga qo'shildi (1, 3, 7, 14-kun).\n\n"
        "Qaysi rejimda tayyorlaylik?",
        parse_mode="HTML",
        reply_markup=topic_actions_kb(topic["id"]),
    )


@dp.message(F.document)
async def handle_doc(message: types.Message):
    doc = message.document
    fname = doc.file_name or "fayl"
    if not fname.lower().endswith((".pdf", ".docx", ".txt")):
        await message.answer("📄 Faqat <b>PDF, Word (.docx)</b> yoki <b>TXT</b> fayllarni yuboring.", parse_mode="HTML")
        return

    wait = await message.answer("📥 Fayl o'qilmoqda va tozalanmoqda...")
    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    raw_text = extract_text_from_file(buf.getvalue(), fname)
    cfg = get_cfg(message.from_user.id)
    txt = smart_clean_text(raw_text) if cfg["clean"] else raw_text.strip()
    await wait.delete()

    if not txt:
        await message.answer("❌ Fayldan matn ajratib bo'lmadi (skanerlangan rasm-PDF bo'lishi mumkin).")
        return

    title = os.path.splitext(fname)[0][:40]
    topic = save_topic(message.from_user.id, title, txt)
    await message.answer(
        f"📘 <b>{title}</b> qabul qilindi ({len(txt)} belgi).\n"
        "📅 Interval takrorlashga qo'shildi (1, 3, 7, 14-kun).\n\n"
        "Qaysi rejimda tayyorlaylik?",
        parse_mode="HTML",
        reply_markup=topic_actions_kb(topic["id"]),
    )


async def spaced_repetition_worker():
    while True:
        await asyncio.sleep(1800)  # Har 30 daqiqada tekshiradi
        now = time.time()
        for uid, topics in list(user_topics.items()):
            for t in topics:
                days_passed = (now - t["created_at"]) / 86400
                for d in SR_DAYS:
                    if days_passed >= d and d not in t["sent_days"]:
                        t["sent_days"].append(d)
                        try:
                            await bot.send_message(
                                uid,
                                f"📅 <b>Takrorlash vaqti ({d}-kun)!</b>\n"
                                f"📘 Mavzu: <b>{t['title']}</b>\n"
                                "Xotirada mustahkamlash uchun Pareto yoki Active Recall ni bosing:",
                                parse_mode="HTML",
                                reply_markup=topic_actions_kb(t["id"]),
                            )
                        except Exception:
                            pass


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", lambda req: web.Response(text="AI Repetitor Bot ishlayapti!"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN topilmadi!")
    await start_health_server()
    asyncio.create_task(spaced_repetition_worker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
