import asyncio
import base64
import html
import io
import json
import os
import re
import tempfile
import time
import aiohttp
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
palace_waiting = {}    # uid -> topic_id
prof_sessions = {}     # uid -> {tid, q_num, last_q}
sim_cache = {}         # uid -> {tid, choices: [{label, outcome}]}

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
        [
            InlineKeyboardButton(text="🎬 Kino-vizualizatsiya", callback_data=f"act:kino:{topic_id}"),
            InlineKeyboardButton(text="🎮 Amaliy Simulyator", callback_data=f"act:sim:{topic_id}"),
        ],
        [
            InlineKeyboardButton(text="🗺️ Mindmap (Rasm)", callback_data=f"act:mindmap:{topic_id}"),
            InlineKeyboardButton(text="🏛️ Xotira Saroyi", callback_data=f"act:palace:{topic_id}"),
        ],
        [
            InlineKeyboardButton(text="👨‍🏫 Qattiqqo'l Professor", callback_data=f"act:prof:{topic_id}"),
            InlineKeyboardButton(text="🎨 Rangli Skript", callback_data=f"act:script:{topic_id}"),
        ],
        [
            InlineKeyboardButton(text="🃏 Quizlet / Anki", callback_data=f"act:cards:{topic_id}"),
            InlineKeyboardButton(text="💡 Oddiy analogiya", callback_data=f"act:analogy:{topic_id}"),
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


def split_text(text: str, max_len: int = 4000) -> list[str]:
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


async def send_long_text(message: types.Message, text: str, reply_markup=None):
    parts = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [text]
    for idx, part in enumerate(parts):
        rm = reply_markup if idx == len(parts) - 1 else None
        try:
            await message.answer(part, parse_mode="HTML", reply_markup=rm)
        except Exception:
            await message.answer(re.sub(r"<[^>]+>", "", part), reply_markup=rm)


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
    uid = message.from_user.id
    prof_sessions.pop(uid, None)
    feynman_waiting.pop(uid, None)
    palace_waiting.pop(uid, None)
    await message.answer(
        "🎓 <b>Assalomu alaykum! Super AI-Repetitor botingiz tayyor.</b>\n\n"
        "Menga <b>matn</b> yoki <b>PDF / Word (.docx) / TXT</b> fayl yuboring:\n"
        "• 🔊 To'liq audio | 🎙️ Podkast | ⚡ Pareto 80/20\n"
        "• 🧠 Active Recall + Quiz | 🗣️ Feynman tekshiruv\n"
        "• 🎬 Kino-vizualizatsiya | 🎮 Amaliy Simulyator\n"
        "• 🗺️ Mindmap rasm | 🏛️ Xotira Saroyi (rasmli mnemonika)\n"
        "• 👨‍🏫 Qattiqqo'l Professor | 🎨 Rangli Skript (HTML)\n"
        "• 🃏 Quizlet/Anki fayl | 💡 Oddiy analogiya | 📅 /takrorlash\n\n"
        "Sozlamalarni pastdan tanlang:",
        parse_mode="HTML",
        reply_markup=settings_kb(uid),
    )


@dp.message(Command("takrorlash"))
async def cmd_review(message: types.Message):
    topics = user_topics.get(message.from_user.id, [])
    if not topics:
        await message.answer("📅 Hozircha saqlangan mavzular yo'q. Matn yoki fayl yuboring.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📘 {t['title']}", callback_data=f"open:{t['id']}")]
        for t in reversed(topics[-10:])
    ])
    await message.answer("📅 <b>Saqlangan mavzularingiz:</b>", parse_mode="HTML", reply_markup=kb)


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
        await cb.answer("Mavzu topilmadi — qayta yuboring.", show_alert=True)
        return
    await cb.message.answer(
        f"📘 <b>{html.escape(t['title'])}</b>\nQaysi usulda o'zlashtiramiz?",
        parse_mode="HTML",
        reply_markup=topic_actions_kb(t["id"]),
    )
    await cb.answer()


@dp.callback_query(F.data == "prof:stop")
async def cb_prof_stop(cb: types.CallbackQuery):
    prof_sessions.pop(cb.from_user.id, None)
    await cb.message.answer("👨‍🏫 Og'zaki imtihon yakunlandi! Yaxshi tayyorgarlik bo'ldi.")
    await cb.answer()


@dp.callback_query(F.data.startswith("sim:"))
async def cb_sim_choice(cb: types.CallbackQuery):
    _, tid_str, idx_str = cb.data.split(":")
    uid = cb.from_user.id
    data = sim_cache.get(uid)
    if not data or str(data["tid"]) != tid_str:
        await cb.answer("Simulyatsiya eskirgan — tugmani qayta bosing.", show_alert=True)
        return
    idx = int(idx_str)
    choice = data["choices"][idx]
    await cb.answer()
    await send_long_text(
        cb.message,
        f"🎮 <b>Sizning tanlovingiz:</b> {html.escape(choice['label'])}\n\n"
        f"📌 <b>Natija va tahlil:</b>\n{html.escape(choice['outcome'])}",
    )


@dp.callback_query(F.data.startswith("act:"))
async def cb_action(cb: types.CallbackQuery):
    _, action, tid_str = cb.data.split(":")
    uid = cb.from_user.id
    t = find_topic(uid, int(tid_str))
    if not t:
        await cb.answer("Mavzu topilmadi — fayl yoki matnni qayta yuboring.", show_alert=True)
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
                "Quyidagi o'quv matni asosida O'zbek tilida juda jonli va esda qolarli podkast suhbati tuz. "
                "Ikki boshlovchi: Madina (qiziqarli savollar beradi) va Sardor (sodda va chuqur tushuntiradi). "
                "10-14 ta replika bo'lsin. Faqat JSON massiv qaytar: "
                "[{\"speaker\":\"madina\",\"text\":\"...\"}, {\"speaker\":\"sardor\",\"text\":\"...\"}]\n\n"
                f"MATN:\n{text[:14000]}"
            )
            dialogue = parse_json_block(await ask_gemini(prompt))
            await st.edit_text("🎧 Podkast ovozlashtirilmoqda...")
            combined = bytearray()
            for turn in dialogue:
                spk = "female" if str(turn.get("speaker", "")).lower().startswith("m") else "male"
                line = str(turn.get("text", "")).strip()
                if not line:
                    continue
                combined.extend(await tts_to_bytes(line, VOICES["uz"][spk], cfg["rate"]))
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
                "O'zbek tilida 2 daqiqada eshitishga qulay, ravon konspekt yoz (180-280 so'z, "
                "yulduzchasiz, tabiiy nutq uslubida).\n\n"
                f"MATN:\n{text[:15000]}"
            )
            summary = await ask_gemini(prompt)
            await send_long_text(cb.message, f"⚡ <b>Pareto 80/20 — {html.escape(title)}</b>\n\n{html.escape(summary)}")
            audio = await tts_to_bytes(summary, VOICES["uz"][cfg["gender"]], cfg["rate"])
            await send_audio_bytes(cb.message, audio, f"Pareto - {title}", cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Pareto xatoligi: {e}")

    elif action == "recall":
        st = await cb.message.answer("🧠 Active Recall audio-test va Quiz tuzilmoqda...")
        try:
            prompt = (
                "Quyidagi matndan imtihon uchun 5 ta eng muhim savol tuz (O'zbek tilida). "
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
                    combined.extend(await tts_to_bytes(f"{idx}-savol. {item['q']}", VOICES["uz"]["female"], cfg["rate"]))
                    combined.extend(PAUSE_4_SEC)
                    combined.extend(await tts_to_bytes(f"To'g'ri javob: {item['a']}", VOICES["uz"]["male"], cfg["rate"]))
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
        prof_sessions.pop(uid, None)
        feynman_waiting[uid] = t["id"]
        await cb.message.answer(
            f"🗣️ <b>Feynman usuli — {html.escape(title)}</b>\n\n"
            "Mavzuni o'z so'zingiz bilan <b>ovozli xabar (Voice)</b> qilib gapirib bering. "
            "Men eshitib, kuchli va unutilgan joylaringizni ko'rsatib beraman!",
            parse_mode="HTML",
        )

    elif action == "kino":
        st = await cb.message.answer("🎬 Mavzu 3D kino ssenariysiga aylantirilmoqda...")
        try:
            prompt = (
                "Quyidagi o'quv mavzusini ko'z oldida xuddi kinodek gavdalanadigan, yorqin vizual obrazlar, "
                "ranglar, harakat va his-tuyg'ularga boy hikoya-ssenariyga aylantir (O'zbek tilida, 220-320 so'z, "
                "yulduzchasiz va belgilarsiz). O'quvchi voqeani ichida yurgandek his qilsin.\n\n"
                f"MATN:\n{text[:14000]}"
            )
            story = await ask_gemini(prompt)
            await send_long_text(cb.message, f"🎬 <b>Kino-vizualizatsiya — {html.escape(title)}</b>\n\n{html.escape(story)}")
            audio = await tts_to_bytes(story, VOICES["uz"][cfg["gender"]], cfg["rate"])
            await send_audio_bytes(cb.message, audio, f"Kino - {title}", cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Kino xatoligi: {e}")

    elif action == "sim":
        st = await cb.message.answer("🎮 Real hayotiy simulyatsiya yaratilmoqda...")
        try:
            prompt = (
                "Quyidagi mavzuni o'quvchi 'qo'l bilan ushlab, o'zi bajarib ko'rgandek' his qilishi uchun "
                "bitta real hayotiy vaziyat (roleplay ssenariy) va 3 ta qaror varianti tuz (O'zbek tilida). "
                "Faqat JSON obyekt qaytar:\n"
                "{\"scenario\": \"Vaziyat tavsifi (3-4 gap)\", "
                "\"choices\": [{\"label\": \"Qisqa tugma matni (40 belgigacha)\", "
                "\"outcome\": \"Bu qarorning oqibati va mavzu bo'yicha to'g'ri/xato tahlili (3-4 gap)\"}]}\n\n"
                f"MATN:\n{text[:14000]}"
            )
            data = parse_json_block(await ask_gemini(prompt))
            choices = data.get("choices", [])[:3]
            sim_cache[uid] = {"tid": t["id"], "choices": choices}
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"{i+1}. {c['label'][:45]}", callback_data=f"sim:{t['id']}:{i}")]
                for i, c in enumerate(choices)
            ])
            await st.delete()
            await send_long_text(
                cb.message,
                f"🎮 <b>Amaliy Simulyator — {html.escape(title)}</b>\n\n"
                f"{html.escape(data.get('scenario', ''))}\n\n"
                "👇 <b>Siz qaysi qarorni qabul qilasiz?</b>",
                reply_markup=kb,
            )
        except Exception as e:
            await st.edit_text(f"⚠️ Simulyator xatoligi: {e}")

    elif action == "mindmap":
        st = await cb.message.answer("🗺️ Mindmap (Aql xaritasi) chizilmoqda...")
        try:
            prompt = (
                "Quyidagi mavzu uchun Mermaid.js 'graph TD' formatida toza, tushunarli Aql xaritasi (Mindmap) tuz. "
                "Qoidalar: faqat lotin harflari va raqamlar ishlat (apostrof, qo'shtirnoq, qavs ishlatma!), "
                "tugunlar qisqa (2-4 so'z), jami 10-16 ta tugun bo'lsin. Faqat mermaid kodini qaytar.\n"
                "Misol:\ngraph TD\n  A[Asosiy Mavzu] --> B[1-qism]\n  A --> C[2-qism]\n  B --> D[Fakt 1]\n\n"
                f"MATN:\n{text[:12000]}"
            )
            mcode = await ask_gemini(prompt)
            mcode = re.sub(r"^```(?:mermaid)?\s*|\s*```$", "", mcode.strip(), flags=re.I)
            encoded = base64.urlsafe_b64encode(mcode.encode("utf-8")).decode("ascii")
            url = f"https://mermaid.ink/img/{encoded}?bgColor=white"
            async with aiohttp.ClientSession() as sess:
                async with sess.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    if resp.status == 200:
                        img_bytes = await resp.read()
                        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                            tmp.write(img_bytes)
                            tmp_path = tmp.name
                        try:
                            await cb.message.answer_photo(
                                photo=FSInputFile(tmp_path),
                                caption=f"🗺️ <b>Mindmap — {html.escape(title)}</b>",
                                parse_mode="HTML",
                            )
                        finally:
                            if os.path.exists(tmp_path):
                                os.remove(tmp_path)
                        await st.delete()
                        return
            await st.edit_text(f"🗺️ <b>Mindmap (matn ko'rinishida) — {html.escape(title)}</b>\n\n<pre>{html.escape(mcode)}</pre>", parse_mode="HTML")
        except Exception as e:
            await st.edit_text(f"⚠️ Mindmap xatoligi: {e}")

    elif action == "palace":
        palace_waiting[uid] = t["id"]
        await cb.message.answer(
            f"🏛️ <b>Xotira Saroyi — {html.escape(title)}</b>\n\n"
            "Menga xonangiz, darsxonangiz yoki yaxshi biladigan ko'changizning <b>rasmini</b> yuboring.\n"
            "Men rasmdagi ko'zga ko'ringan 6–8 ta aniq nuqtani topib, mavzuning eng muhim ma'lumotlarini "
            "o'sha joylarga unutilmas mnemonik obrazlar bilan joylab beraman!",
            parse_mode="HTML",
        )

    elif action == "prof":
        st = await cb.message.answer("👨‍🏫 Professor imtihon savolini tayyorlamoqda...")
        try:
            prompt = (
                "Sen universitetning talabchan, lekin adolatli professorisan. Quyidagi mavzu bo'yicha "
                "talabaning haqiqiy tushunchasini sinaydigan 1-imtihon savolini ber (O'zbek tilida, 2-3 gap).\n\n"
                f"MATN:\n{text[:12000]}"
            )
            q1 = await ask_gemini(prompt)
            prof_sessions[uid] = {"tid": t["id"], "q_num": 1, "last_q": q1}
            stop_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🛑 Imtihonni tugatish", callback_data="prof:stop")]
            ])
            await st.delete()
            await send_long_text(
                cb.message,
                f"👨‍🏫 <b>Og'zaki imtihon (1-savol) — {html.escape(title)}</b>\n\n"
                f"{html.escape(q1)}\n\n"
                "🎙️ <i>Javobingizni ovozli xabar (Voice) yoki matn qilib yuboring.</i>",
                reply_markup=stop_kb,
            )
        except Exception as e:
            await st.edit_text(f"⚠️ Professor xatoligi: {e}")

    elif action == "script":
        st = await cb.message.answer("🎨 Rangli yodlash skripti (HTML) tayyorlanmoqda...")
        try:
            prompt = (
                "Quyidagi matnni qisqartirmasdan, og'zaki yodlab gapirib berishga qulay qilib formatla (O'zbek tilida). "
                "Faqat HTML paragraflar (<p>...</p>) qaytar va muhim joylarni quyidagi teglar bilan ajrat:\n"
                "- <span class='red'><b>...</b></span> — atamalar, sanalar, raqamlar va asosiy tushunchalar\n"
                "- <span class='green'><b>...</b></span> — asosiy ta'riflar va muhim qoidalar\n"
                "- <span class='blue'><b>...</b></span> — misollar, sabab-oqibat va xulosalar\n"
                "<html> yoki <body> teglarini yozma, faqat <p> teglarini qaytar.\n\n"
                f"MATN:\n{text[:10000]}"
            )
            body_html = await ask_gemini(prompt)
            body_html = re.sub(r"^```(?:html)?\s*|\s*```$", "", body_html.strip(), flags=re.I)
            full_html = (
                "<!DOCTYPE html><html lang='uz'><head><meta charset='UTF-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                f"<title>{html.escape(title)}</title>"
                "<style>body{font-family:system-ui,sans-serif;max-width:760px;margin:20px auto;padding:16px;"
                "line-height:1.75;font-size:18px;background:#fafafa;color:#1a1a1a}"
                "h1{font-size:22px;border-bottom:2px solid #ddd;padding-bottom:8px}"
                ".red{color:#c62828;background:#ffebee;padding:1px 4px;border-radius:4px}"
                ".green{color:#2e7d32;background:#e8f5e9;padding:1px 4px;border-radius:4px}"
                ".blue{color:#1565c0;background:#e3f2fd;padding:1px 4px;border-radius:4px}"
                ".legend{font-size:14px;margin-bottom:16px}</style></head><body>"
                f"<h1>🎨 {html.escape(title)}</h1>"
                "<div class='legend'><span class='red'><b>Qizil:</b> Atama/Raqam</span> &nbsp; "
                "<span class='green'><b>Yashil:</b> Asosiy fikr</span> &nbsp; "
                "<span class='blue'><b>Ko'k:</b> Misol/Xulosa</span></div>"
                f"{body_html}</body></html>"
            )
            with tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w", encoding="utf-8") as tmp:
                tmp.write(full_html)
                tmp_path = tmp.name
            try:
                await cb.message.answer_document(
                    document=FSInputFile(tmp_path, filename=f"Skript_{title}.html"),
                    caption="🎨 Tayyor! Faylni bosib Chrome'da ochsangiz, rangli yodlash skripti chiqadi.",
                )
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Skript xatoligi: {e}")

    elif action == "cards":
        st = await cb.message.answer("🃏 Quizlet / Anki kartochkalari tuzilmoqda...")
        try:
            prompt = (
                "Quyidagi mavzudan eng muhim 15-20 ta 'Atama va Ta'rif' (yoki Savol va Javob) juftligini tuz. "
                "Har bir qatorda Atama va Ta'rifni faqat bitta TAB (\\t) bilan ajrat (raqam qo'yma, sarlavha yozma).\n\n"
                f"MATN:\n{text[:14000]}"
            )
            cards_txt = await ask_gemini(prompt)
            cards_txt = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", cards_txt.strip(), flags=re.I)
            with tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w", encoding="utf-8") as tmp:
                tmp.write(cards_txt)
                tmp_path = tmp.name
            try:
                await cb.message.answer_document(
                    document=FSInputFile(tmp_path, filename=f"Quizlet_Anki_{title}.txt"),
                    caption="🃏 Tayyor! Bu faylni to'g'ridan-to'g'ri Quizlet (Import) yoki Anki'ga yuklashingiz mumkin.",
                )
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Kartochka xatoligi: {e}")

    elif action == "analogy":
        st = await cb.message.answer("💡 Oddiy hayotiy analogiya o'ylab topilmoqda...")
        try:
            prompt = (
                "Quyidagi murakkab mavzuni 10 yoshli bola ham darhol tushunadigan qilib, kundalik hayotdagi "
                "oddiy narsalar (masalan, bozor, osh pishirish, futbol yoki yo'l harakati) misolida tushuntirib ber "
                "(O'zbek tilida, 140-220 so'z, yulduzchasiz).\n\n"
                f"MATN:\n{text[:14000]}"
            )
            analog = await ask_gemini(prompt)
            await send_long_text(cb.message, f"💡 <b>Oddiy tilda — {html.escape(title)}</b>\n\n{html.escape(analog)}")
            audio = await tts_to_bytes(analog, VOICES["uz"][cfg["gender"]], cfg["rate"])
            await send_audio_bytes(cb.message, audio, f"Analogiya - {title}", cfg["fmt"])
            await st.delete()
        except Exception as e:
            await st.edit_text(f"⚠️ Analogiya xatoligi: {e}")


@dp.message(F.photo)
async def handle_photo_palace(message: types.Message):
    uid = message.from_user.id
    tid = palace_waiting.get(uid)
    t = find_topic(uid, tid) if tid else (user_topics.get(uid, [None])[-1])
    if not t:
        await message.answer("🏛️ Avval biror mavzu (matn yoki fayl) yuboring, so'ng Xotira Saroyi uchun rasm tashlang.")
        return

    st = await message.answer("🏛️ Rasmdagi nuqtalar aniqlanib, ma'lumotlar joylashtirilmoqda...")
    try:
        photo = message.photo[-1]
        buf = io.BytesIO()
        await bot.download(photo, destination=buf)
        img_part = gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")
        prompt = (
            "Sen mnemonika va 'Xotira Saroyi' (Method of Loci) ustasisan. "
            "Yuborilgan rasmni diqqat bilan ko'r va undagi ko'zga yaqqol tashlanadigan 6-8 ta aniq obyekt/nuqtani "
            "(chapdan o'ngga tartibda) ajratib ol. So'ngra quyidagi o'quv mavzusining eng muhim faktlarini "
            "har bir nuqtaga g'ayrioddiy, kulgili va ko'z oldida muhrlanib qoladigan vizual obraz bilan bog'lab ber "
            "(O'zbek tilida, aniq raqamlangan ro'yxat shaklida).\n\n"
            f"MAVZU ({t['title']}):\n{t['text'][:12000]}"
        )
        palace_text = await ask_gemini(prompt, extra_parts=[img_part])
        palace_waiting.pop(uid, None)
        await st.delete()
        await send_long_text(
            message,
            f"🏛️ <b>Xotira Saroyi — {html.escape(t['title'])}</b>\n\n{html.escape(palace_text)}",
        )
    except Exception as e:
        await st.edit_text(f"⚠️ Xotira Saroyi xatoligi: {e}")


async def evaluate_prof_answer(message: types.Message, answer_text: str = None, audio_part=None):
    uid = message.from_user.id
    sess = prof_sessions.get(uid)
    t = find_topic(uid, sess["tid"])
    if not t:
        prof_sessions.pop(uid, None)
        await message.answer("Mavzu topilmadi — qayta yuboring.")
        return

    st = await message.answer("👨‍🏫 Professor javobingizni baholamoqda...")
    try:
        q_num = sess["q_num"]
        extra = [audio_part] if audio_part else []
        user_ans = f"TALABA JAVOBI: {answer_text}" if answer_text else "TALABA JAVOBI: (yuqoridagi ovozli xabarda)"
        next_step = (
            f"Keyin {q_num + 1}-imtihon savolini ber."
            if q_num < 5
            else "Bu 5-oxirgi savol edi, umumiy yakuniy baho va qisqa maslahat ber."
        )
        prompt = (
            "Sen talabchan, adolatli universitet professorisan. Talaba sening savolingga javob berdi. "
            "Javobni asl mavzu bilan solishtirib O'zbek tilida qisqa bahola:\n"
            "1) 📊 Baho (5 ballik tizimda)\n"
            "2) ✅ To'g'ri joylari va ⚠️ kamchiliklari\n"
            f"3) {next_step}\n\n"
            f"SAVOL: {sess['last_q']}\n{user_ans}\n\nASL MAVZU:\n{t['text'][:11000]}"
        )
        reply = await ask_gemini(prompt, extra_parts=extra)
        await st.delete()
        if q_num >= 5:
            prof_sessions.pop(uid, None)
            await send_long_text(message, f"👨‍🏫 <b>Imtihon yakuni:</b>\n\n{html.escape(reply)}")
        else:
            sess["q_num"] += 1
            sess["last_q"] = reply
            stop_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🛑 Imtihonni tugatish", callback_data="prof:stop")]
            ])
            await send_long_text(message, f"👨‍🏫 <b>Professor javobi:</b>\n\n{html.escape(reply)}", reply_markup=stop_kb)
    except Exception as e:
        await st.edit_text(f"⚠️ Baholashda xatolik: {e}")


@dp.message(F.voice)
async def handle_voice(message: types.Message):
    uid = message.from_user.id
    if uid in prof_sessions:
        buf = io.BytesIO()
        await bot.download(message.voice, destination=buf)
        audio_part = gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="audio/ogg")
        await evaluate_prof_answer(message, audio_part=audio_part)
        return

    tid = feynman_waiting.get(uid)
    t = find_topic(uid, tid) if tid else (user_topics.get(uid, [None])[-1])
    if not t:
        await message.answer("🗣️ Avval biror mavzu (matn yoki fayl) yuboring, so'ng ovozli javob bering.")
        return

    st = await message.answer("👂 Ovozli javobingiz tahlil qilinmoqda...")
    try:
        buf = io.BytesIO()
        await bot.download(message.voice, destination=buf)
        audio_part = gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="audio/ogg")
        prompt = (
            "Foydalanuvchi Feynman usuli bo'yicha quyidagi mavzuni ovozli xabarda o'z so'zi bilan tushuntirdi. "
            "Ovozni tinglab, asl matn bilan solishtirib O'zbek tilida baho ber:\n"
            "1) ✅ To'g'ri tushuntirilgan joylar\n"
            "2) ⚠️ Unutilgan muhim fikrlar\n"
            "3) ❌ Xato joylar (agar bo'lsa)\n"
            "4) 📊 O'zlashtirish darajasi (100% dan)\n\n"
            f"ASL MAVZU ({t['title']}):\n{t['text'][:12000]}"
        )
        feedback = await ask_gemini(prompt, extra_parts=[audio_part])
        feynman_waiting.pop(uid, None)
        await st.delete()
        await send_long_text(message, f"🗣️ <b>Feynman tahlili — {html.escape(t['title'])}</b>\n\n{html.escape(feedback)}")
    except Exception as e:
        await st.edit_text(f"⚠️ Feynman tahlilida xatolik: {e}")


@dp.message(F.text)
async def handle_text(message: types.Message):
    if message.text.startswith("/"):
        return
    uid = message.from_user.id
    if uid in prof_sessions:
        await evaluate_prof_answer(message, answer_text=message.text.strip())
        return

    cfg = get_cfg(uid)
    txt = smart_clean_text(message.text) if cfg["clean"] else message.text.strip()
    if len(txt) < 3:
        return
    title = txt[:35].strip() + ("..." if len(txt) > 35 else "")
    topic = save_topic(uid, title, txt)
    await message.answer(
        f"✅ <b>Matn qabul qilindi</b> ({len(txt)} belgi)\n"
        "📅 Interval takrorlashga qo'shildi (1, 3, 7, 14-kun).\n\n"
        "Qaysi rejimda o'zlashtiramiz?",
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
        f"📘 <b>{html.escape(title)}</b> qabul qilindi ({len(txt)} belgi).\n"
        "📅 Interval takrorlashga qo'shildi (1, 3, 7, 14-kun).\n\n"
        "Qaysi rejimda o'zlashtiramiz?",
        parse_mode="HTML",
        reply_markup=topic_actions_kb(topic["id"]),
    )


async def spaced_repetition_worker():
    while True:
        await asyncio.sleep(1800)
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
                                f"📘 Mavzu: <b>{html.escape(t['title'])}</b>\n"
                                "Xotirada mustahkamlash uchun Pareto, Mindmap yoki Active Recall ni bosing:",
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
