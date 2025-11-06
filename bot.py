import asyncio
import json
import os
import sqlite3
import logging
from io import BytesIO

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.enums import ChatMemberStatus
from dotenv import load_dotenv
from PIL import Image
import google.generativeai as genai

# ============== Logging ==============
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s:%(lineno)d - %(message)s"
)
log = logging.getLogger("moviebot")

# ============== ENV ==============
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
REQUIRE_SUBSCRIPTION = os.getenv("REQUIRE_SUBSCRIPTION", "true").lower() == "true"
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME")  # @username канала
CHANNEL_ID = os.getenv("CHANNEL_ID")              # -100xxxxxxxxxx

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in .env")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY is missing in .env")
if REQUIRE_SUBSCRIPTION and not (CHANNEL_USERNAME or CHANNEL_ID):
    log.warning("REQUIRE_SUBSCRIPTION=true, but CHANNEL_USERNAME/CHANNEL_ID not set.")

# ============== Gemini init & model pick ==============
genai.configure(api_key=GEMINI_API_KEY)

PREFERRED_SUFFIXES = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-image",
]

def pick_available_model() -> str:
    try:
        names = [m.name for m in genai.list_models()]
        norm = [n.split("/")[-1] for n in names]
        for suf in PREFERRED_SUFFIXES:
            if suf in norm:
                return suf
        for n in norm:
            if n.startswith("gemini-2.5-flash"):
                return n
        for n in norm:
            if n.startswith("gemini-2.5") or n.startswith("gemini-2.0"):
                return n
    except Exception as e:
        log.warning(f"list_models failed: {e}")
    return "gemini-2.5-flash"

GEMINI_MODEL_NAME = pick_available_model()
log.info(f"Using Gemini model: {GEMINI_MODEL_NAME}")

# ============== Telegram bot ==============
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ============== DB (user language) ==============
DB_PATH = "users.db"

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                lang TEXT NOT NULL
            )
        """)
        conn.commit()

def set_user_lang(user_id: int, lang: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO users (user_id, lang)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang
        """, (user_id, lang))
        conn.commit()

def get_user_lang(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("SELECT lang FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        return row[0] if row else None

def clear_user_lang(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        conn.commit()

# ============== I18N ==============
LANGS = {"RU": "Русский", "GB": "English", "ES": "Español"}

TEXT = {
    "GREET": {
        "RU": "Привет! Отправь фото фильма или воспользуйся меню ниже.",
        "GB": "Hi! Send a movie screenshot/poster or use the menu below.",
        "ES": "¡Hola! Envía una imagen/captura de la película o usa el menú abajo.",
    },
    "SEARCHING": {"RU": "Идёт поиск...", "GB": "Searching...", "ES": "Buscando..."},
    "SUCCESS_FMT": {
        "RU": "Это фильм: {title} ({year})",
        "GB": "The movie is: {title} ({year})",
        "ES": "La película es: {title} ({year})",
    },
    "TITLE_ONLY": {
        "RU": "Похоже, это: {title} (год не распознан)",
        "GB": "Looks like: {title} (year not recognized)",
        "ES": "Parece: {title} (año no reconocido)",
    },
    "FAIL": {
        "RU": "Не удалось определить фильм.",
        "GB": "Could not identify the movie.",
        "ES": "No se pudo identificar la película.",
    },
    "SUB_REQ": {
        "RU": "Чтобы пользоваться ботом, подпишись на канал {channel} и попробуй снова.",
        "GB": "Please subscribe to {channel} to use this bot.",
        "ES": "Suscríbete a {channel} para usar este bot.",
    },
    "CHOOSE_LANG": "Choose language / Выберите язык / Elige idioma",
    "HELP": {
        "RU": "Отправь фото/скриншот кадра или постера фильма — сначала появится «Идёт поиск...», затем название и год. Кнопки внизу помогут сменить язык или перезапустить бота.",
        "GB": "Send a photo/screenshot of a frame or poster — you’ll see “Searching...” then the movie title & year. Use buttons below to change language or restart.",
        "ES": "Envía una foto/captura de un fotograma o póster: verás “Buscando...” y luego el título y el año. Usa los botones abajo para cambiar idioma o reiniciar.",
    }
}

# кнопки меню (ReplyKeyboard)
MENU_BUTTONS = {
    "IDENTIFY": {"RU": "🎬 Определить фильм", "GB": "🎬 Identify movie", "ES": "🎬 Identificar película"},
    "LANG":     {"RU": "🌐 Сменить язык",     "GB": "🌐 Change language", "ES": "🌐 Cambiar idioma"},
    "RESTART":  {"RU": "🔁 Перезапуск",       "GB": "🔁 Restart",          "ES": "🔁 Reiniciar"},
    "HELP":     {"RU": "ℹ️ Помощь",          "GB": "ℹ️ Help",            "ES": "ℹ️ Ayuda"},
}

def main_menu_kb(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        resize_keyboard=True,
        keyboard=[
            [KeyboardButton(text=MENU_BUTTONS["IDENTIFY"][lang])],
            [KeyboardButton(text=MENU_BUTTONS["LANG"][lang]), KeyboardButton(text=MENU_BUTTONS["RESTART"][lang])],
            [KeyboardButton(text=MENU_BUTTONS["HELP"][lang])],
        ],
    )

# инлайн-клавиатура выбора языка + «назад»
def lang_inline_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.add(
        InlineKeyboardButton(text="English", callback_data="lang_GB"),
        InlineKeyboardButton(text="Русский", callback_data="lang_RU"),
        InlineKeyboardButton(text="Español", callback_data="lang_ES"),
    )
    kb.row(InlineKeyboardButton(text="⬅️ Back", callback_data="back_main"))
    return kb.as_markup()

# ============== Subscription check ==============
async def is_subscribed(user_id: int) -> bool:
    chat_id = CHANNEL_ID if CHANNEL_ID else CHANNEL_USERNAME
    if not chat_id:
        return False
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in {
            ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR
        }
    except Exception as e:
        log.warning(f"get_chat_member failed: {e}")
        return False

# ============== Gemini helpers ==============
def _pil_from_bytes(data: bytes) -> Image.Image:
    return Image.open(BytesIO(data)).convert("RGB")

def _extract_json(text: str) -> dict | None:
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = s.strip("`")
        lines = s.splitlines()
        if lines and lines[0].strip().lower() in ("json", "javascript"):
            s = "\n".join(lines[1:])
    try:
        return json.loads(s)
    except Exception:
        pass
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(s[start:end+1])
        except Exception:
            return None
    return None

def _debug_dump_gemini(resp):
    try:
        txt = getattr(resp, "text", None)
        log.info(f"Gemini.raw_text = {repr(txt)}")
        for i, c in enumerate(getattr(resp, "candidates", []) or []):
            fr = getattr(c, "finish_reason", None)
            log.info(f"candidate[{i}].finish_reason = {fr}")
    except Exception as e:
        log.warning(f"_debug_dump_gemini error: {e}")

# NOTE: локализуем название под язык пользователя
LANG_CODE = {"RU": "ru", "GB": "en", "ES": "es"}

async def identify_movie_with_gemini(image_bytes: bytes, lang: str):
    """
    Возвращает (title_localized:str|None, year:int|None).
    Просим модель выдать название на выбранном языке.
    """
    try:
        model = genai.GenerativeModel(
            GEMINI_MODEL_NAME,
            generation_config={
                "temperature": 0.2,
                "response_mime_type": "application/json",
            },
        )
        code = LANG_CODE.get(lang, "en")
        prompt = (
            f"You are a movie identifier. Look at the poster/screenshot and identify the movie or TV show.\n"
            f"Return ONLY JSON with this exact schema:\n"
            f'{{"title":"<title localized to {code}>","year":2001}}\n'
            f"If you cannot identify, return {{\"title\": null, \"year\": null}}. No extra fields."
        )
        img = _pil_from_bytes(image_bytes)
        resp = model.generate_content([prompt, img])
        _debug_dump_gemini(resp)
        text = (getattr(resp, "text", "") or "").strip()

        data = _extract_json(text)
        if not data:
            return None, None

        title, year = data.get("title"), data.get("year")
        if isinstance(year, str) and year.isdigit():
            year = int(year)

        if title and isinstance(year, int):
            return title, year
        if title and not year:
            return title, None
        return None, None
    except Exception as e:
        log.error(f"Gemini error: {e}")
        return None, None

# ============== Handlers ==============
async def greet_with_menu(message: Message, lang: str):
    await message.answer(TEXT["GREET"][lang], reply_markup=main_menu_kb(lang))

@dp.message(CommandStart())
async def on_start(message: Message):
    uid = message.from_user.id
    lang = get_user_lang(uid)
    if not lang:
        await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())
    else:
        await greet_with_menu(message, lang)

@dp.message(Command("help"))
async def on_help(message: Message):
    uid = message.from_user.id
    lang = get_user_lang(uid) or "GB"
    await message.answer(TEXT["HELP"][lang], reply_markup=main_menu_kb(lang))

@dp.message(Command("language"))
async def on_language(message: Message):
    await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())

@dp.message(Command("restart"))
async def on_restart(message: Message):
    clear_user_lang(message.from_user.id)
    await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())

@dp.callback_query(F.data == "back_main")
async def on_back_main(cq: CallbackQuery):
    lang = get_user_lang(cq.from_user.id) or "GB"
    await cq.message.edit_text(TEXT["GREET"][lang])
    await bot.send_message(cq.from_user.id, "⬇️", reply_markup=main_menu_kb(lang))
    await cq.answer()

@dp.callback_query(F.data.startswith("lang_"))
async def on_lang_selected(cq: CallbackQuery):
    lang = cq.data.split("_", 1)[1]
    if lang not in LANGS:
        await cq.answer("Unknown language", show_alert=True)
        return
    set_user_lang(cq.from_user.id, lang)
    await cq.message.edit_text(f"{LANGS[lang]} ✓")
    # показать главное меню
    await bot.send_message(cq.from_user.id, TEXT["GREET"][lang], reply_markup=main_menu_kb(lang))
    await cq.answer()

# ====== Text buttons handling ======
@dp.message(F.text.in_({v["RU"] for v in [MENU_BUTTONS["IDENTIFY"], MENU_BUTTONS["LANG"], MENU_BUTTONS["RESTART"], MENU_BUTTONS["HELP"]]} |
                        {v["GB"] for v in [MENU_BUTTONS["IDENTIFY"], MENU_BUTTONS["LANG"], MENU_BUTTONS["RESTART"], MENU_BUTTONS["HELP"]]} |
                        {v["ES"] for v in [MENU_BUTTONS["IDENTIFY"], MENU_BUTTONS["LANG"], MENU_BUTTONS["RESTART"], MENU_BUTTONS["HELP"]]}))
async def on_menu_button(message: Message):
    uid = message.from_user.id
    lang = get_user_lang(uid) or "GB"
    text = message.text

    if text == MENU_BUTTONS["IDENTIFY"][lang]:
        # просто подсказываем, что нужно прислать фото
        await message.answer({"RU":"Пришли фото/скриншот фильма 😊",
                              "GB":"Send a movie photo/screenshot 😊",
                              "ES":"Envía una foto/captura de la película 😊"}[lang],
                             reply_markup=main_menu_kb(lang))
    elif text == MENU_BUTTONS["LANG"][lang]:
        await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())
    elif text == MENU_BUTTONS["RESTART"][lang]:
        clear_user_lang(uid)
        await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())
    elif text == MENU_BUTTONS["HELP"][lang]:
        await message.answer(TEXT["HELP"][lang], reply_markup=main_menu_kb(lang))

@dp.message(F.photo)
async def on_photo(message: Message):
    uid = message.from_user.id
    lang = get_user_lang(uid)
    if not lang:
        await message.answer(TEXT["CHOOSE_LANG"], reply_markup=lang_inline_kb())
        return

    # subscription gate (если включено)
    if REQUIRE_SUBSCRIPTION and not await is_subscribed(uid):
        channel_label = CHANNEL_USERNAME if CHANNEL_USERNAME else f"channel ID {CHANNEL_ID}"
        await message.answer(TEXT["SUB_REQ"][lang].format(channel=channel_label), reply_markup=main_menu_kb(lang))
        return

    # immediate feedback
    await message.answer(TEXT["SEARCHING"][lang])

    # download photo
    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        data = await bot.download_file(file.file_path)
        image_bytes = data.read()
    except Exception as e:
        log.error(f"Download error: {e}")
        await message.answer(TEXT["FAIL"][lang], reply_markup=main_menu_kb(lang))
        return

    title, year = await identify_movie_with_gemini(image_bytes, lang)
    if title and year:
        await message.answer(TEXT["SUCCESS_FMT"][lang].format(title=title, year=year), reply_markup=main_menu_kb(lang))
    elif title and not year:
        await message.answer(TEXT["TITLE_ONLY"][lang].format(title=title), reply_markup=main_menu_kb(lang))
    else:
        await message.answer(TEXT["FAIL"][lang], reply_markup=main_menu_kb(lang))

@dp.message()
async def on_other(message: Message):
    uid = message.from_user.id
    lang = get_user_lang(uid) or "GB"
    await message.answer(TEXT["GREET"][lang], reply_markup=main_menu_kb(lang))

# ============== Main ==============
async def main():
    init_db()
    log.info(f"Bot is running... (subscription={'ON' if REQUIRE_SUBSCRIPTION else 'OFF'}, model={GEMINI_MODEL_NAME})")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
