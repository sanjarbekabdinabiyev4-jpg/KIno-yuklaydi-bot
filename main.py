import os
import sys
import logging
import asyncio
import time
from aiohttp import web

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command, Filter, StateFilter, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# database.py dan barcha amaliyotlarni import qilish
import database as db

# ─────────────────────── SOZLAMALAR ───────────────────────

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip() or "8840237336:AAFPK3HUNi6nv4ITMWobtvL5Mcc8Fi0NvUk"
BOT_NAME = os.getenv("BOT_NAME", "Kino & Serial Bot")
BOT_USERNAME = os.getenv("BOT_USERNAME", "Kinodownloaderbot").replace("@", "").strip()

# Bot egasining Telegram ID raqami (Sanjarbek - @abdinabiyev_0_9)
# Faqatgina ushbu yagona foydalanuvchi to'liq admin huquqiga ega bo'ladi
OWNER_ID = 6639882356
ADMIN_IDS = [OWNER_ID]

if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN .env faylida ko'rsatilmagan!")

# Logging sozlamalari
_log_handlers = [logging.StreamHandler(stream=sys.stdout)]
try:
    _log_handlers.append(logging.FileHandler("bot.log", encoding="utf-8"))
except Exception:
    pass  # Render yoki read-only filesystem da fayl yaratib bo'lmasa o'tkazib yuboriladi

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_log_handlers,
)
logger = logging.getLogger(__name__)

import re


def extract_episode_number(caption: str | None, filename: str | None = None) -> int | None:
    """Telegram kanalidan forward qilingan videoning izohidan (caption) yoki fayl nomidan qism raqamini aniqlaydi."""
    for text in (caption or "", filename or ""):
        if not text:
            continue

        # 1. 1-qism, 01-qism, 1 - qism, 1_qism, 1-seriya, 1-серия, 1-қисм, 1-bölüm
        m = re.search(r'(\d+)\s*[-_.]?\s*(?:qism|qismi|seriya|seriyasi|seriy|ep|episode|серия|серии|серияси|қисм|қисми|кисм|кисми|bölüm|bolum)', text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val

        # 2. Qism 1, Seriya: 5, Серия 1, Ep. 06, Episode 5
        m = re.search(r'(?:qism|qismi|seriya|seriyasi|seriy|ep|episode|серия|серии|серияси|қисм|қисми|кисм|кисми|bölüm|bolum)[\s.:#№\-_]*(\d+)', text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val

        # 3. S01E08 or E08 / e8
        m = re.search(r'(?:[sS]\d+)?\s*[eE](\d+)', text)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val

        # 4. #25, №05, [01], (12)
        m = re.search(r'(?:[#№]|\[|\()(\d{1,3})(?:\]|\))?', text)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val

        # 5. Fayl nomidagi raqam (masalan: Serial_01.mp4 yoki 01.mp4)
        m = re.search(r'(?:^|[_\-\s])(\d{1,3})(?:\.mp4|\.mkv|\.avi|$)', text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if val > 0:
                return val

    return None


bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())


# ─────────────────────── FSM HOLATLARI ───────────────────────

class AddMovieStates(StatesGroup):
    waiting_video = State()
    waiting_nomi  = State()
    waiting_janri = State()
    waiting_tili  = State()
    waiting_sifat = State()
    confirm       = State()


class AddSeriesStates(StatesGroup):
    waiting_title  = State()   # Serial nomi
    waiting_genre  = State()   # Serial janri
    waiting_poster = State()   # Serial posteri/rasmi


class SetPosterStates(StatesGroup):
    waiting_series_code = State()  # Qaysi serialga rasm qo'yiladi
    waiting_photo       = State()  # Yuborilgan rasm


class AddEpisodeStates(StatesGroup):
    waiting_series_code = State()  # Qaysi serial kodi
    waiting_video       = State()  # Qismlar videosi (ketma-ket yoki birdaniga)


class SearchStates(StatesGroup):
    waiting_query = State()


class AddChannelStates(StatesGroup):
    waiting_channel_id   = State()  # @username yoki -100xxx
    waiting_channel_name = State()  # Kanal nomi
    waiting_channel_url  = State()  # Kanal linki


class BroadcastStates(StatesGroup):
    waiting_message = State()
    confirm         = State()


# ─────────────────────── ADMIN FILTRI ───────────────────────

class IsAdmin(Filter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user_id = event.from_user.id if event.from_user else 0
        return user_id in ADMIN_IDS


# ─────────────────────── MAJBURIY OBUNANI TEKSHIRISH ───────────────────────

# Tezkor kesh: har bir foydalanuvchi obunasini 3 daqiqa xotirada saqlaydi (tezkor javob berish uchun)
_sub_cache: dict[int, float] = {}
_channels_cache: list[dict] | None = None
_channels_cache_expire: float = 0.0


def invalidate_channels_cache() -> None:
    global _channels_cache, _channels_cache_expire
    _channels_cache = None
    _channels_cache_expire = 0.0


async def get_cached_channels() -> list[dict]:
    global _channels_cache, _channels_cache_expire
    now = time.time()
    if _channels_cache is None or now > _channels_cache_expire:
        _channels_cache = await db.get_all_channels()
        _channels_cache_expire = now + 120.0  # 2 daqiqa kesh
    return _channels_cache


async def check_user_subscriptions(user_id: int, force: bool = False) -> list[dict]:
    """Foydalanuvchi obuna bo'lmagan kanallar ro'yxatini qaytaradi (tezkor kesh bilan)."""
    if user_id in ADMIN_IDS:
        return []

    now = time.time()
    # Agar yaqindagina obuna tasdiqlangan bo'lsa, Telegram API ga ortiqcha so'rov yubormasdan tez javob beramiz
    if not force and user_id in _sub_cache and now < _sub_cache[user_id]:
        return []

    channels = await get_cached_channels()
    if not channels:
        return []

    unsubscribed = []
    for ch in channels:
        ch_id = ch["channel_id"]
        try:
            member = await bot.get_chat_member(chat_id=ch_id, user_id=user_id)
            if member.status not in ("creator", "administrator", "member"):
                unsubscribed.append(ch)
        except TelegramBadRequest as e:
            err = str(e).lower()
            if "member not found" in err or "participant_id_invalid" in err or "user not found" in err:
                unsubscribed.append(ch)
            else:
                logger.warning(f"Kanal obunasini tekshirishda ogohlantirish ({ch_id}): {e}")
        except Exception as e:
            logger.warning(f"Kanal obunasini tekshirishda ogohlantirish ({ch_id}): {e}")
            pass

    if not unsubscribed:
        _sub_cache[user_id] = now + 1800.0  # 30 daqiqa obunani eslab qoladi
    else:
        _sub_cache.pop(user_id, None)

    return unsubscribed


def sub_channels_kb(unsubscribed: list[dict]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for ch in unsubscribed:
        builder.row(InlineKeyboardButton(text=f"📢 {ch['channel_name']}", url=ch["channel_url"]))
    builder.row(InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="check_sub"))
    return builder.as_markup()


# ─────────────────────── KLAVIATURALAR ───────────────────────

def main_menu_kb(is_admin: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🔍 Nom bo'yicha qidirish", callback_data="search_by_name"),
        InlineKeyboardButton(text="🔢 Kod bo'yicha qidirish", callback_data="search_by_code"),
    )
    builder.row(
        InlineKeyboardButton(text="🎬 Barcha kinolar",   callback_data="all_movies"),
        InlineKeyboardButton(text="📺 Barcha seriallar", callback_data="all_series"),
    )
    builder.row(
        InlineKeyboardButton(text="🧸 Multfilmlar",      callback_data="all_cartoons"),
    )
    if is_admin:
        builder.row(
            InlineKeyboardButton(text="⚙️ Admin Panel", callback_data="admin_panel"),
        )
    return builder.as_markup()


def admin_panel_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="➕ Kino qo'shish", callback_data="admin_add_movie"),
        InlineKeyboardButton(text="📺 Yangi serial yaratish", callback_data="admin_create_series"),
    )
    builder.row(
        InlineKeyboardButton(text="🧸 Multfilm qo'shish", callback_data="admin_add_cartoon"),
        InlineKeyboardButton(text="➕ Serialga qism qo'shish", callback_data="admin_add_episode"),
    )
    builder.row(
        InlineKeyboardButton(text="🖼️ Serialga rasm qo'yish", callback_data="admin_set_poster"),
        InlineKeyboardButton(text="🗑️ Qismlarni tozalash", callback_data="admin_clear_episodes"),
    )
    builder.row(
        InlineKeyboardButton(text="📊 Statistika", callback_data="admin_stats"),
        InlineKeyboardButton(text="📢 Majburiy obuna (Kanallar)", callback_data="admin_channels"),
    )
    builder.row(
        InlineKeyboardButton(text="✉️ Xabar tarqatish (Hammaga)", callback_data="admin_broadcast"),
        InlineKeyboardButton(text="🔗 Kanal havolalari (Linklar)", callback_data="admin_all_links"),
    )
    builder.row(
        InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"),
    )
    return builder.as_markup()


def back_to_menu_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))
    return builder.as_markup()


def back_to_admin_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="⚙️ Admin Panel", callback_data="admin_panel"),
        InlineKeyboardButton(text="🏠 Bosh menyu",   callback_data="main_menu"),
    )
    return builder.as_markup()


async def safe_edit_text(
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Rasm yoki media xabarlarda edit_text xato bermasligi uchun xavfsiz tahrirlash."""
    if call.message.photo or call.message.video or call.message.document:
        try:
            await call.message.delete()
        except Exception:
            pass
        await call.message.answer(text, reply_markup=reply_markup)
    else:
        try:
            await call.message.edit_text(text, reply_markup=reply_markup)
        except TelegramBadRequest as e:
            err = str(e).lower()
            if "there is no text in the message to edit" in err:
                await call.message.answer(text, reply_markup=reply_markup)
            elif "message is not modified" in err:
                pass
            else:
                raise


def confirm_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ Saqlash", callback_data="confirm_save"),
        InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action"),
    )
    return builder.as_markup()


def episodes_paginated_kb(
    series_code: int,
    episodes: list[dict],
    page: int = 0,
    per_page: int = 10,
) -> InlineKeyboardMarkup:
    """Serialning qismlarini 10 tadan sahifalab chiqaruvchi klaviatura."""
    builder = InlineKeyboardBuilder()
    total_episodes = len(episodes)
    total_pages = max(1, (total_episodes + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    end_idx = start_idx + per_page
    page_episodes = episodes[start_idx:end_idx]

    # 10 ta qism tugmasi (qatoriga 2 tadan)
    for ep in page_episodes:
        num = ep["episode_num"]
        builder.button(
            text=f"▶️ {num}-qism",
            callback_data=f"ep_{series_code}_{num}",
        )
    builder.adjust(2)

    # 10 ta 10 ta sahifalash navigatsiyasi
    nav_buttons = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="◀️ Oldingi", callback_data=f"eppage_{series_code}_{page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop")
        )
    if page < total_pages - 1:
        nav_buttons.append(
            InlineKeyboardButton(text="Keyingi ▶️", callback_data=f"eppage_{series_code}_{page + 1}")
        )
    if nav_buttons:
        builder.row(*nav_buttons)

    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))
    return builder.as_markup()


# ─────────────────────── FOYDALANUVCHI: /start, /myid, MENYU ───────────────────────

async def deliver_payload(target: Message, payload: str) -> bool:
    """
    start=... parametri orqali kelgan so'rovni bajaradi (Deep Linking).
    Formatlar:
      - ep_{series_code}_{ep_num} (masalan: ep_2_1, ep_2_51)
      - ser_{series_code} yoki serial_{series_code}
      - kino_{kino_kodi} yoki movie_{kino_kodi}
      - raqam (masalan: 2, 5)
    """
    payload = (payload or "").strip()
    if not payload:
        return False

    # 1. Muayyan qism: ep_2_1 yoki ep_2_51
    if payload.startswith("ep_"):
        parts = payload.split("_")
        if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
            s_code = int(parts[1])
            ep_num = int(parts[2])
            file_id = await db.get_episode_file_id(s_code, ep_num)
            if file_id:
                series = await db.get_series_by_code(s_code)
                title = series["title"] if series else f"Serial {s_code}"
                caption = (
                    f"📺 <b>{title}</b>\n"
                    f"🎬 <b>{ep_num}-qism</b>\n\n"
                    f"🔢 Serial kodi: <code>{s_code}</code>"
                )
                builder = InlineKeyboardBuilder()
                builder.row(InlineKeyboardButton(text="📺 Barcha qismlar", callback_data=f"series_info_{s_code}"))
                builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="main_menu"))
                try:
                    await target.answer_video(
                        video=file_id,
                        caption=caption,
                        protect_content=True,
                        reply_markup=builder.as_markup(),
                    )
                except Exception:
                    await target.answer_document(
                        document=file_id,
                        caption=caption,
                        protect_content=True,
                        reply_markup=builder.as_markup(),
                    )
                return True
            else:
                await target.answer(
                    f"⚠️ Kechirasiz, ushbu serialning <b>{ep_num}-qismi</b> hozircha bazada mavjud emas.",
                    reply_markup=back_to_menu_kb(),
                )
                return True

    # 2. Serial barcha qismlari: ser_2 yoki serial_2
    if payload.startswith("ser_") or payload.startswith("serial_"):
        raw_code = payload.replace("serial_", "").replace("ser_", "")
        if raw_code.isdigit():
            s_code = int(raw_code)
            series = await db.get_series_by_code(s_code)
            if series:
                episodes = await db.get_episodes(s_code)
                text = (
                    f"📺 <b>{series['title']}</b>\n\n"
                    f"🔢 <b>Kodi:</b> <code>{series['code']}</code>\n"
                    f"🎭 <b>Janr:</b> {series['genre']}\n"
                    f"📼 <b>Mavjud qismlar:</b> {len(episodes)} ta\n\n"
                    f"Tomosha qilish uchun kerakli qismni tanlang 👇"
                )
                markup = episodes_paginated_kb(s_code, episodes, page=0, per_page=10)
                if series.get("poster_file_id"):
                    try:
                        await target.answer_photo(
                            photo=series["poster_file_id"],
                            caption=text,
                            reply_markup=markup,
                        )
                        return True
                    except Exception:
                        pass
                await target.answer(text, reply_markup=markup)
                return True

    # 3. Kino: kino_5 yoki movie_5
    if payload.startswith("kino_") or payload.startswith("movie_"):
        raw_code = payload.replace("movie_", "").replace("kino_", "")
        if raw_code.isdigit():
            k_code = int(raw_code)
            movie = await db.get_movie_by_code(k_code)
            if movie:
                caption = (
                    f"🎬 <b>{movie['nomi']}</b>\n\n"
                    f"🎭 Janr: {movie['janri']}\n"
                    f"🌐 Til: {movie['tili']}\n"
                    f"💿 Sifat: {movie['sifat']}\n"
                    f"🔢 Kodi: <code>{movie['kino_kodi']}</code>"
                )
                builder = InlineKeyboardBuilder()
                builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="main_menu"))
                try:
                    await target.answer_video(
                        video=movie["video_file_id"],
                        caption=caption,
                        protect_content=True,
                        reply_markup=builder.as_markup(),
                    )
                except Exception:
                    await target.answer_document(
                        document=movie["video_file_id"],
                        caption=caption,
                        protect_content=True,
                        reply_markup=builder.as_markup(),
                    )
                return True

    # 4. Toza raqam: masalan "2" yoki "5"
    if payload.isdigit():
        code = int(payload)
        series = await db.get_series_by_code(code)
        if series:
            episodes = await db.get_episodes(code)
            text = (
                f"📺 <b>{series['title']}</b>\n\n"
                f"🔢 <b>Kodi:</b> <code>{series['code']}</code>\n"
                f"🎭 <b>Janr:</b> {series['genre']}\n"
                f"📼 <b>Mavjud qismlar:</b> {len(episodes)} ta\n\n"
                f"Tomosha qilish uchun kerakli qismni tanlang 👇"
            )
            markup = episodes_paginated_kb(code, episodes, page=0, per_page=10)
            if series.get("poster_file_id"):
                try:
                    await target.answer_photo(
                        photo=series["poster_file_id"],
                        caption=text,
                        reply_markup=markup,
                    )
                    return True
                except Exception:
                    pass
            await target.answer(text, reply_markup=markup)
            return True

        movie = await db.get_movie_by_code(code)
        if movie:
            caption = (
                f"🎬 <b>{movie['nomi']}</b>\n\n"
                f"🎭 Janr: {movie['janri']}\n"
                f"🌐 Til: {movie['tili']}\n"
                f"💿 Sifat: {movie['sifat']}\n"
                f"🔢 Kodi: <code>{movie['kino_kodi']}</code>"
            )
            builder = InlineKeyboardBuilder()
            builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="main_menu"))
            try:
                await target.answer_video(
                    video=movie["video_file_id"],
                    caption=caption,
                    protect_content=True,
                    reply_markup=builder.as_markup(),
                )
            except Exception:
                await target.answer_document(
                    document=movie["video_file_id"],
                    caption=caption,
                    protect_content=True,
                    reply_markup=builder.as_markup(),
                )
            return True

    return False


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    # Fon rejimida foydalanuvchini bazaga kiritish (javob qaytish tezligini oshirish uchun)
    asyncio.create_task(db.add_or_update_user(user.id, user.full_name, user.username))
    is_admin = user.id in ADMIN_IDS

    payload = (command.args or "").strip()

    unsubscribed = await check_user_subscriptions(user.id)
    if unsubscribed:
        if payload:
            await state.update_data(pending_payload=payload)
        await message.answer(
            f"👋 Assalomu alaykum, <b>{user.full_name}</b>!\n\n"
            f"⚠️ <b>Botdan to'liq foydalanish va so'ralgan videoni olish uchun homiy kanalimizga obuna bo'ling:</b>",
            reply_markup=sub_channels_kb(unsubscribed),
        )
        return

    # Agar start payload (deep link) orqali kelsa (masalan kanal postidagi tugmadan)
    if payload:
        delivered = await deliver_payload(message, payload)
        if delivered:
            return

    await message.answer(
        f"👋 Assalomu alaykum, <b>{user.full_name}</b>!\n\n"
        f"🎬 <b>{BOT_NAME}</b> ga xush kelibsiz!\n\n"
        f"Qidirayotgan kino yoki serialingizning <b>kodini</b> (raqamini) yuboring, "
        f"yoki quyidagi tugmalardan birini tanlang 👇",
        reply_markup=main_menu_kb(is_admin=is_admin),
    )


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, state: FSMContext) -> None:
    user = call.from_user
    is_admin = user.id in ADMIN_IDS
    unsubscribed = await check_user_subscriptions(user.id, force=True)
    if unsubscribed:
        await call.answer("❌ Hali kanalga obuna bo'lmadingiz! Iltimos, obuna bo'ling.", show_alert=True)
        try:
            await call.message.edit_text(
                f"👋 Assalomu alaykum, <b>{user.full_name}</b>!\n\n"
                f"⚠️ <b>Botdan to'liq foydalanish va videoni olish uchun homiy kanalimizga obuna bo'ling:</b>",
                reply_markup=sub_channels_kb(unsubscribed),
            )
        except Exception:
            pass
        return

    await call.answer("✅ Rahmat! Obuna tasdiqlandi.", show_alert=True)
    data = await state.get_data()
    pending_payload = data.get("pending_payload")
    await state.clear()
    try:
        await call.message.delete()
    except Exception:
        pass

    # Agar foydalanuvchi kanaldagi qism havolasi orqali kirgan bo'lsa, obuna bo'lgach o'sha qismni yuboramiz!
    if pending_payload:
        delivered = await deliver_payload(call.message, pending_payload)
        if delivered:
            return

    await call.message.answer(
        f"👋 Assalomu alaykum, <b>{user.full_name}</b>!\n\n"
        f"🎬 <b>{BOT_NAME}</b> ga xush kelibsiz!\n\n"
        f"Qidirayotgan kino yoki serialingizning <b>kodini</b> (raqamini) yuboring, "
        f"yoki quyidagi tugmalardan birini tanlang 👇",
        reply_markup=main_menu_kb(is_admin=is_admin),
    )


@dp.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    user = message.from_user
    is_admin = user.id in ADMIN_IDS
    role = "Admin" if is_admin else "Foydalanuvchi"
    await message.answer(
        f"<b>Sizning ma'lumotlaringiz:</b>\n\n"
        f"ID: <code>{user.id}</code>\n"
        f"Ism: {user.full_name}\n"
        f"Username: @{user.username or 'yoq'}\n"
        f"Rol: {role}",
    )


@dp.callback_query(F.data == "main_menu")
async def cb_main_menu(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.clear()
    is_admin = call.from_user.id in ADMIN_IDS
    text = f"🎬 <b>{BOT_NAME}</b>\n\nQuyidagi tugmalardan birini tanlang 👇"
    markup = main_menu_kb(is_admin=is_admin)
    if call.message.photo:
        await call.message.delete()
        await call.message.answer(text, reply_markup=markup)
    else:
        await call.message.edit_text(text, reply_markup=markup)


@dp.callback_query(F.data == "search_by_code")
async def cb_search_by_code(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.clear()
    await call.message.edit_text(
        "🔢 <b>Kod bo'yicha qidiruv</b>\n\n"
        "Kino yoki serial kodini (raqamni) yuboring.\n"
        "<i>Misol: 101 yoki 200</i>",
        reply_markup=back_to_menu_kb(),
    )


@dp.callback_query(F.data == "search_by_name")
async def cb_search_by_name(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SearchStates.waiting_query)
    await call.message.edit_text(
        "🔍 <b>Nom bo'yicha qidiruv</b>\n\n"
        "Qidirayotgan kino nomini kiriting:",
        reply_markup=back_to_menu_kb(),
    )


@dp.message(SearchStates.waiting_query)
async def handle_search_query(message: Message, state: FSMContext) -> None:
    await state.clear()
    query = message.text.strip()
    movies = await db.search_movies_by_name(query)

    if not movies:
        await message.answer(
            f"😔 <b>'{query}'</b> bo'yicha kino topilmadi.",
            reply_markup=back_to_menu_kb(),
        )
        return

    builder = InlineKeyboardBuilder()
    text = f"🔍 <b>'{query}'</b> bo'yicha natijalar:\n\n"
    for m in movies:
        text += f"• <b>{m['nomi']}</b> (Kod: <code>{m['kino_kodi']}</code>)\n"
        builder.button(text=f"🎬 {m['nomi']}", callback_data=f"get_movie_{m['kino_kodi']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))

    await message.answer(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data == "all_movies")
async def cb_all_movies(call: CallbackQuery) -> None:
    await call.answer()
    movies = await db.get_all_movies()
    if not movies:
        await call.message.edit_text("📭 Bazada hali kino yo'q.", reply_markup=back_to_menu_kb())
        return

    builder = InlineKeyboardBuilder()
    text = f"🎬 <b>Kinolar ro'yxati</b> ({len(movies)} ta):\n\n"
    for m in movies[:15]:
        text += f"• [{m['kino_kodi']}] {m['nomi']} ({m['sifat']})\n"
        builder.button(text=f"🎬 {m['nomi']}", callback_data=f"get_movie_{m['kino_kodi']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data == "all_series")
async def cb_all_series(call: CallbackQuery) -> None:
    await call.answer()
    series_list = await db.get_all_series()
    if not series_list:
        await call.message.edit_text("📭 Bazada hali serial yo'q.", reply_markup=back_to_menu_kb())
        return

    builder = InlineKeyboardBuilder()
    text = f"📺 <b>Seriallar ro'yxati</b> ({len(series_list)} ta):\n\n"
    for s in series_list:
        text += f"• [{s['code']}] <b>{s['title']}</b> — {s['genre']}\n"
        builder.button(text=f"📺 {s['title']}", callback_data=f"series_info_{s['code']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data == "all_cartoons")
async def cb_all_cartoons(call: CallbackQuery) -> None:
    await call.answer()
    user = call.from_user
    unsubscribed = await check_user_subscriptions(user.id)
    if unsubscribed:
        await call.answer("⚠️ Avval kanalga obuna bo'ling!", show_alert=True)
        await call.message.edit_text(
            "⚠️ <b>Multfilmlarni ko'rish uchun quyidagi homiy kanalimizga obuna bo'ling:</b>",
            reply_markup=sub_channels_kb(unsubscribed),
        )
        return

    data = await db.get_all_cartoons()
    movies = data.get("movies", [])
    series = data.get("series", [])

    if not movies and not series:
        await call.message.edit_text(
            "📭 <b>Bazada hali multfilm yo'q.</b>\n\nTez orada yangi multfilmlar joylanadi!",
            reply_markup=back_to_menu_kb(),
        )
        return

    builder = InlineKeyboardBuilder()
    text = f"🧸 <b>Barcha multfilmlar</b> (Jami: {len(movies) + len(series)} ta):\n\n"

    if movies:
        text += "🎬 <b>1 qismli multfilmlar:</b>\n"
        for m in movies[:10]:
            text += f"• [{m['kino_kodi']}] {m['nomi']} ({m['sifat']})\n"
            builder.button(text=f"🎬 {m['nomi']}", callback_data=f"get_movie_{m['kino_kodi']}")
        text += "\n"

    if series:
        text += "📺 <b>Multserial va Animelar:</b>\n"
        for s in series[:10]:
            text += f"• [{s['code']}] <b>{s['title']}</b>\n"
            builder.button(text=f"📺 {s['title']}", callback_data=f"series_info_{s['code']}")

    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("series_info_"))
async def cb_series_info(call: CallbackQuery) -> None:
    code = int(call.data.split("_")[2])
    series = await db.get_series_by_code(code)
    if not series:
        await call.answer("Serial topilmadi!", show_alert=True)
        return

    episodes = await db.get_episodes(code)
    if not episodes:
        await call.message.edit_text(
            f"📺 <b>{series['title']}</b>\n\n"
            f"🔢 <b>Kodi:</b> <code>{series['code']}</code>\n"
            f"🎭 <b>Janr:</b> {series['genre']}\n\n"
            f"⚠️ <i>Bu serialga hali qismlar yuklanmagan.</i>",
            reply_markup=back_to_menu_kb(),
        )
        return

    text = (
        f"📺 <b>{series['title']}</b>\n\n"
        f"🔢 <b>Kodi:</b> <code>{series['code']}</code>\n"
        f"🎭 <b>Janr:</b> {series['genre']}\n"
        f"📼 <b>Mavjud qismlar:</b> {len(episodes)} ta\n\n"
        f"Tomosha qilish uchun kerakli qismni tanlang 👇"
    )
    markup = episodes_paginated_kb(code, episodes, page=0, per_page=10)
    if series.get("poster_file_id"):
        try:
            await call.message.delete()
            await call.message.answer_photo(
                photo=series["poster_file_id"],
                caption=text,
                reply_markup=markup,
            )
        except Exception:
            await call.message.edit_text(text, reply_markup=markup)
    else:
        await call.message.edit_text(text, reply_markup=markup)


# ─────────────────────── KOD YUBORILGANDA (KINO VA SERIAL) ───────────────────────

@dp.message(StateFilter(None), F.text.regexp(r"^\d+$"))
async def handle_code(message: Message) -> None:
    user = message.from_user
    unsubscribed = await check_user_subscriptions(user.id)
    if unsubscribed:
        await message.answer(
            "⚠️ <b>Kino yoki serialni ko'rish uchun avval homiy kanalimizga obuna bo'ling:</b>",
            reply_markup=sub_channels_kb(unsubscribed),
        )
        return

    code = int(message.text.strip())

    # 1. Seriallar bazasidan tekshiramiz
    series = await db.get_series_by_code(code)
    if series:
        episodes = await db.get_episodes(code)
        if episodes:
            text = (
                f"📺 <b>{series['title']}</b>\n\n"
                f"🔢 <b>Serial kodi:</b> <code>{series['code']}</code>\n"
                f"🎭 <b>Janr:</b> {series['genre']}\n"
                f"📼 <b>Mavjud qismlar:</b> {len(episodes)} ta\n\n"
                f"<i>Tomosha qilish uchun quyidagi qismlardan birini tanlang 👇</i>"
            )
            markup = episodes_paginated_kb(code, episodes, page=0, per_page=10)
            if series.get("poster_file_id"):
                try:
                    await message.answer_photo(
                        photo=series["poster_file_id"],
                        caption=text,
                        reply_markup=markup,
                    )
                except Exception:
                    await message.answer(text, reply_markup=markup)
            else:
                await message.answer(text, reply_markup=markup)
        else:
            await message.answer(
                f"📺 <b>{series['title']}</b>\n\n"
                f"🔢 <b>Serial kodi:</b> <code>{series['code']}</code>\n"
                f"🎭 <b>Janr:</b> {series['genre']}\n\n"
                f"⚠️ <i>Bu serial uchun hali qismlar yuklanmagan.</i>",
                reply_markup=back_to_menu_kb(),
            )
        return

    # 2. Kinolar bazasidan tekshiramiz
    movie = await db.get_movie_by_code(code)
    if movie:
        admin_link = ""
        if user.id in ADMIN_IDS:
            deep_link = f"https://t.me/{BOT_USERNAME}?start=kino_{code}"
            admin_link = f"\n\n🔗 <b>Kanal havolasi (@PostBot uchun):</b>\n<code>{deep_link}</code>"

        caption = (
            f"🎬 <b>{movie['nomi']}</b>\n\n"
            f"🔢 <b>Kod:</b> <code>{movie['kino_kodi']}</code>\n"
            f"🎭 <b>Janr:</b> {movie['janri']}\n"
            f"🌍 <b>Til:</b> {movie['tili']}\n"
            f"📺 <b>Sifat:</b> {movie['sifat']}\n\n"
            f"🔒 <i>Ushbu video himoyalangan (uzatish cheklangan).</i>"
            f"{admin_link}"
        )
        try:
            await message.answer_video(
                video=movie["video_file_id"],
                caption=caption,
                reply_markup=back_to_menu_kb(),
                protect_content=True,
            )
        except Exception:
            try:
                await message.answer_document(
                    document=movie["video_file_id"],
                    caption=caption,
                    reply_markup=back_to_menu_kb(),
                    protect_content=True,
                )
            except Exception as e:
                logger.error(f"Kino yuborishda xatolik: {e}")
                await message.answer("❌ Videoni yuklashda xatolik yuz berdi!", reply_markup=back_to_menu_kb())
        return

    # 3. Topilmadi
    await message.answer(
        f"😔 <b>{code}</b> kodli kino yoki serial topilmadi.\n\n"
        f"Iltimos, kodni to'g'ri kiritganingizni tekshiring.",
        reply_markup=back_to_menu_kb(),
    )


# ─────────────────────── QISMLAR SAHIFALASH (10 ta 10 ta) ───────────────────────

@dp.callback_query(F.data.startswith("eppage_"))
async def cb_episodes_page(call: CallbackQuery) -> None:
    parts = call.data.split("_")
    series_code = int(parts[1])
    page = int(parts[2])

    episodes = await db.get_episodes(series_code)
    markup = episodes_paginated_kb(series_code, episodes, page=page, per_page=10)
    try:
        await call.message.edit_reply_markup(reply_markup=markup)
    except Exception:
        pass
    await call.answer()


@dp.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


# ─────────────────────── SERIAL QISMI BOSILGANDA (ep_ callback) ───────────────────────

@dp.callback_query(F.data.startswith("ep_"))
async def cb_send_episode(call: CallbackQuery) -> None:
    parts = call.data.split("_")
    series_code = int(parts[1])
    episode_num = int(parts[2])

    file_id = await db.get_episode_file_id(series_code, episode_num)
    if not file_id:
        await call.answer("❌ Bu qism videosi topilmadi!", show_alert=True)
        return

    series = await db.get_series_by_code(series_code)
    title = series["title"] if series else "Serial"

    admin_link = ""
    if call.from_user and call.from_user.id in ADMIN_IDS:
        admin_link = f"\n\n🔗 <b>Kanal havolasi (@PostBot uchun):</b>\n<code>https://t.me/{BOT_USERNAME}?start=ep_{series_code}_{episode_num}</code>"

    caption = (
        f"📺 <b>{title}</b>\n"
        f"🎬 <b>{episode_num}-qism</b>\n\n"
        f"🔢 Serial kodi: <code>{series_code}</code>"
        f"{admin_link}"
    )

    try:
        await call.message.answer_video(video=file_id, caption=caption, protect_content=True)
    except Exception:
        try:
            await call.message.answer_document(document=file_id, caption=caption, protect_content=True)
        except Exception as e:
            logger.error(f"Qism yuborishda xatolik: {e}")
            await call.answer("❌ Ushbu qism videosini yuborib bo'lmadi!", show_alert=True)
            return
    await call.answer()


@dp.callback_query(F.data.startswith("get_movie_"))
async def cb_get_movie(call: CallbackQuery) -> None:
    kino_kodi = int(call.data.split("_")[2])
    movie = await db.get_movie_by_code(kino_kodi)
    if not movie:
        await call.answer("Kino topilmadi!", show_alert=True)
        return

    admin_link = ""
    if call.from_user and call.from_user.id in ADMIN_IDS:
        deep_link = f"https://t.me/{BOT_USERNAME}?start=kino_{kino_kodi}"
        admin_link = f"\n\n🔗 <b>Kanal havolasi (@PostBot uchun):</b>\n<code>{deep_link}</code>"

    caption = (
        f"🎬 <b>{movie['nomi']}</b>\n\n"
        f"🔢 <b>Kod:</b> <code>{movie['kino_kodi']}</code>\n"
        f"🎭 <b>Janr:</b> {movie['janri']}\n"
        f"📺 <b>Sifat:</b> {movie['sifat']}\n\n"
        f"🔒 <i>Ushbu video himoyalangan (uzatish cheklangan).</i>"
        f"{admin_link}"
    )
    try:
        await call.message.answer_video(video=movie["video_file_id"], caption=caption, protect_content=True)
    except Exception:
        try:
            await call.message.answer_document(document=movie["video_file_id"], caption=caption, protect_content=True)
        except Exception as e:
            logger.error(f"Kino yuborishda xatolik: {e}")
            await call.answer("❌ Ushbu kinoni yuborib bo'lmadi!", show_alert=True)
            return
    await call.answer()


# ─────────────────────── ADMIN PANEL VA STATISTIKA ───────────────────────

@dp.message(Command("admin"), IsAdmin())
async def cmd_admin(message: Message) -> None:
    await message.answer(
        "⚙️ <b>Admin Panel</b>\n\nKerakli amaliyotni tanlang 👇",
        reply_markup=admin_panel_kb(),
    )


@dp.message(Command("admin"))
async def cmd_admin_denied(message: Message) -> None:
    await message.answer("❌ Ushbu buyruq faqat bot administratori uchun!")


@dp.callback_query(F.data == "admin_panel", IsAdmin())
async def cb_admin_panel(call: CallbackQuery) -> None:
    await call.answer()
    await safe_edit_text(
        call,
        "⚙️ <b>Admin Panel</b>\n\nKerakli amaliyotni tanlang 👇",
        reply_markup=admin_panel_kb(),
    )


@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel_denied(call: CallbackQuery) -> None:
    await call.answer("❌ Ushbu bo'lim faqat bot administratori uchun!", show_alert=True)


@dp.callback_query(F.data == "admin_stats", IsAdmin())
async def cb_admin_stats(call: CallbackQuery) -> None:
    await call.answer()
    movies_count = await db.get_movies_count()
    series_count = await db.get_series_count()
    users_count  = await db.get_users_count()

    text = (
        f"📊 <b>Bot Statistikasi</b>\n\n"
        f"🎬 Kinolar soni:      <b>{movies_count}</b> ta\n"
        f"📺 Seriallar soni:    <b>{series_count}</b> ta\n"
        f"👥 Foydalanuvchilar: <b>{users_count}</b> ta"
    )
    await safe_edit_text(call, text, reply_markup=back_to_admin_kb())


@dp.callback_query(F.data == "admin_all_links", IsAdmin())
async def cb_admin_all_links(call: CallbackQuery) -> None:
    await call.answer()
    movies = await db.get_all_movies()
    series = await db.get_all_series()

    text = (
        "🔗 <b>Kanal uchun to'g'ridan-to'g'ri havolalar (@PostBot uchun):</b>\n\n"
        "<i>💡 Ushbu havolalarni nusxalab (@PostBot orqali) kanalingizdagi post tugmasiga qo'ysangiz, "
        "odamlar bitta bosishda videoni oladi (faqat homiy kanalga obuna bo'lganlar).</i>\n\n"
    )

    if movies:
        text += "🎬 <b>Kinolar va 1 qismli multfilmlar:</b>\n"
        for m in movies:
            link = f"https://t.me/{BOT_USERNAME}?start=kino_{m['kino_kodi']}"
            text += f"• <b>{m['nomi']}</b> (Kod: <code>{m['kino_kodi']}</code>)\n  👉 <code>{link}</code>\n"
        text += "\n"

    if series:
        text += "📺 <b>Seriallar va Animelar (Barcha qismlar):</b>\n"
        for s in series:
            link = f"https://t.me/{BOT_USERNAME}?start=ser_{s['code']}"
            text += f"• <b>{s['title']}</b> (Kod: <code>{s['code']}</code>)\n  👉 <code>{link}</code>\n"

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="◀️ Admin Panel", callback_data="admin_panel"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


# ─────────────────────── ADMIN: XABAR TARQATISH (BROADCAST) ───────────────────────

@dp.callback_query(F.data == "admin_broadcast", IsAdmin())
async def cb_admin_broadcast_start(call: CallbackQuery, state: FSMContext) -> None:
    users_count = await db.get_users_count()
    await state.set_state(BroadcastStates.waiting_message)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action"))

    await call.message.edit_text(
        f"✉️ <b>Barcha foydalanuvchilarga xabar tarqatish</b>\n\n"
        f"👥 Hozirda bazada jami: <b>{users_count} ta</b> foydalanuvchi bor.\n\n"
        f"Barcha foydalanuvchilarga yubormoqchi bo'lgan xabaringizni yuboring.\n"
        f"<i>💡 Bu oddiy matn, rasm, video, audio yoki kanaldan forward qilingan post bo'lishi mumkin!</i>\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=builder.as_markup(),
    )


@dp.message(BroadcastStates.waiting_message, IsAdmin())
async def fsm_broadcast_message(message: Message, state: FSMContext) -> None:
    users_count = await db.get_users_count()
    await state.update_data(
        broadcast_chat_id=message.chat.id,
        broadcast_message_id=message.message_id,
    )
    await state.set_state(BroadcastStates.confirm)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🚀 Ha, hammaga yuborilsin!", callback_data="confirm_broadcast"))
    builder.row(InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action"))

    await message.reply(
        f"📢 <b>Ushbu xabarni barcha foydalanuvchilarga ({users_count} ta) yuborishni tasdiqlaysizmi?</b>\n\n"
        f"Yuqoridagi xabaringiz barcha foydalanuvchilarga o'z holicha yetkaziladi.",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(BroadcastStates.confirm, F.data == "confirm_broadcast", IsAdmin())
async def cb_confirm_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    chat_id = data.get("broadcast_chat_id")
    message_id = data.get("broadcast_message_id")
    await state.clear()

    if not chat_id or not message_id:
        await call.message.edit_text("❌ Xabar ma'lumoti topilmadi!", reply_markup=back_to_admin_kb())
        return

    user_ids = await db.get_all_user_ids()
    total = len(user_ids)

    await call.message.edit_text(f"⏳ <b>Xabar yuborilmoqda...</b>\n\nJami: {total} ta foydalanuvchi.")

    sent = 0
    blocked = 0

    for uid in user_ids:
        try:
            await bot.copy_message(chat_id=uid, from_chat_id=chat_id, message_id=message_id)
            sent += 1
            await asyncio.sleep(0.04)  # Telegram limitiga tushmaslik uchun (25 msg/s)
        except Exception:
            blocked += 1

    await call.message.answer(
        f"🎉 <b>Xabar tarqatish muvaffaqiyatli yakunlandi!</b>\n\n"
        f"✅ Yetkazildi: <b>{sent} ta</b>\n"
        f"❌ Yetib bormadi (botni bloklagan): <b>{blocked} ta</b>\n"
        f"👥 Jami foydalanuvchilar: <b>{total} ta</b>",
        reply_markup=back_to_admin_kb(),
    )


# ─────────────────────── ADMIN: MAJBURIY OBUNA (KANALLAR) ───────────────────────

@dp.callback_query(F.data == "admin_channels", IsAdmin())
async def cb_admin_channels(call: CallbackQuery) -> None:
    channels = await db.get_all_channels()
    builder = InlineKeyboardBuilder()

    text = f"📢 <b>Majburiy obuna kanallari</b> ({len(channels)} ta):\n\n"
    if not channels:
        text += "<i>Hozircha hech qanday majburiy kanal ulanmagan.</i>\n\n"
    else:
        for idx, ch in enumerate(channels, 1):
            text += f"{idx}. <b>{ch['channel_name']}</b> ({ch['channel_id']})\n"
            builder.row(
                InlineKeyboardButton(
                    text=f"❌ O'chirish: {ch['channel_name']}",
                    callback_data=f"del_channel_{ch['id']}",
                )
            )

    builder.row(InlineKeyboardButton(text="➕ Yangi kanal qo'shish", callback_data="add_channel_start"))
    builder.row(InlineKeyboardButton(text="⚙️ Admin Panel", callback_data="admin_panel"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("del_channel_"), IsAdmin())
async def cb_delete_channel(call: CallbackQuery) -> None:
    ch_id = int(call.data.split("_")[2])
    channels = await db.get_all_channels()
    target = next((c for c in channels if c["id"] == ch_id), None)
    if target:
        await db.delete_channel(target["channel_id"])
        invalidate_channels_cache()
        await call.answer(f"✅ {target['channel_name']} kanali o'chirildi!", show_alert=True)
    await cb_admin_channels(call)


@dp.callback_query(F.data == "add_channel_start", IsAdmin())
async def cb_add_channel_start(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddChannelStates.waiting_channel_id)
    await call.message.edit_text(
        "📢 <b>Yangi kanal qo'shish</b>\n\n"
        "<b>1-qadam:</b> Kanalning <b>@username</b> yoki ID sini yuboring:\n"
        "<i>Misol: @cinemaworldbysanjar yoki -1001234567890</i>\n\n"
        "⚠️ <i>Eslatma: Bot o'sha kanalga <b>Admin</b> qilib qo'shilgan bo'lishi shart!</i>\n"
        "<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


@dp.message(AddChannelStates.waiting_channel_id, IsAdmin())
async def fsm_channel_id(message: Message, state: FSMContext) -> None:
    ch_id = message.text.strip()
    if not (ch_id.startswith("@") or ch_id.startswith("-100")):
        if "t.me/" in ch_id:
            ch_id = "@" + ch_id.split("t.me/")[-1].split("/")[0].replace("@", "")
        else:
            ch_id = "@" + ch_id.replace("@", "")

    # Bot kanal adminligini tekshirib ko'ramiz
    try:
        chat = await bot.get_chat(ch_id)
        default_name = chat.title or "Kanal"
        default_url = f"https://t.me/{chat.username}" if chat.username else f"https://t.me/{ch_id.replace('@', '')}"
        await state.update_data(channel_id=ch_id, channel_name=default_name, channel_url=default_url)
        await state.set_state(AddChannelStates.waiting_channel_name)
        await message.answer(
            f"✅ Kanal topildi: <b>{default_name}</b>\n\n"
            f"<b>2-qadam:</b> Kanal nomini tasdiqlang yoki yangi nom yozing:\n"
            f"<i>Misol: {default_name}</i>"
        )
    except Exception as e:
        logger.warning(f"Kanalni tekshirishda xatolik: {e}")
        await state.update_data(channel_id=ch_id)
        await state.set_state(AddChannelStates.waiting_channel_name)
        await message.answer(
            f"<b>2-qadam:</b> Kanal nomini kiriting:\n"
            f"<i>Misol: Cinema World</i>"
        )


@dp.message(AddChannelStates.waiting_channel_name, IsAdmin())
async def fsm_channel_name(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    await state.update_data(channel_name=name)
    data = await state.get_data()
    default_url = data.get("channel_url", "")
    await state.set_state(AddChannelStates.waiting_channel_url)
    hint = f"\n<i>Tavsiya: {default_url}</i>" if default_url else ""
    await message.answer(
        f"<b>3-qadam:</b> Kanalning to'liq taklif havolasini (linkini) kiriting:{hint}\n"
        f"<i>Misol: https://t.me/cinemaworldbysanjar</i>"
    )


@dp.message(AddChannelStates.waiting_channel_url, IsAdmin())
async def fsm_channel_url(message: Message, state: FSMContext) -> None:
    url = message.text.strip()
    data = await state.get_data()
    ch_id = data["channel_id"]
    name = data["channel_name"]

    success = await db.add_channel(channel_id=ch_id, channel_name=name, channel_url=url)
    invalidate_channels_cache()
    await state.clear()

    if success:
        await message.answer(
            f"🎉 <b>Kanal muvaffaqiyatli qo'shildi!</b>\n\n"
            f"📢 Nomi: <b>{name}</b>\n"
            f"🆔 ID: <code>{ch_id}</code>\n"
            f"🔗 Havola: {url}\n\n"
            f"Endi bot barcha yangi foydalanuvchilardan ushbu kanalga obuna bo'lishni talab qiladi.",
            reply_markup=back_to_admin_kb(),
        )
    else:
        await message.answer("❌ Kanalni saqlashda xatolik yuz berdi.", reply_markup=back_to_admin_kb())


# ─────────────────────── ADMIN: MULTFILM QO'SHISH (FSM) ───────────────────────

@dp.callback_query(F.data == "admin_add_cartoon", IsAdmin())
async def cb_admin_add_cartoon(call: CallbackQuery) -> None:
    await call.answer()
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🎬 1 qismli multfilm (kino)", callback_data="add_cartoon_movie"),
        InlineKeyboardButton(text="📺 Ko'p qismli multfilm (serial)", callback_data="add_cartoon_series"),
    )
    builder.row(InlineKeyboardButton(text="🔙 Admin Panel", callback_data="admin_panel"))

    await safe_edit_text(
        call,
        "🧸 <b>Multfilm qo'shish</b>\n\n"
        "Qaysi turdagi multfilm qo'shmoqchisiz?\n\n"
        "• <b>1 qismli multfilm</b> — to'liq metrajli multfilm kino (masalan: <i>Shrek, Moana</i>)\n"
        "• <b>Ko'p qismli multfilm</b> — qismlardan iborat multserial yoki anime (masalan: <i>Masha va Medved, Naruto</i>)",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data == "add_cartoon_movie", IsAdmin())
async def cb_add_cartoon_movie(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    next_code = await db.get_next_code()
    await state.update_data(kino_kodi=next_code, is_cartoon=True)
    await state.set_state(AddMovieStates.waiting_video)
    await call.message.edit_text(
        f"🎬 <b>1 qismli multfilm qo'shish</b>\n\n"
        f"🔢 Ushbu multfilm uchun avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>1-qadam:</b> Multfilm videosini yuboring 👇\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


@dp.callback_query(F.data == "add_cartoon_series", IsAdmin())
async def cb_add_cartoon_series(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    next_code = await db.get_next_code()
    await state.update_data(code=next_code, is_cartoon=True)
    await state.set_state(AddSeriesStates.waiting_title)
    await call.message.edit_text(
        f"📺 <b>Ko'p qismli multfilm / Anime yaratish</b>\n\n"
        f"🔢 Ushbu multserial uchun avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>1-qadam:</b> Multserial yoki Anime nomini kiriting:\n"
        f"<i>Misol: Masha va Medved</i>\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


# ─────────────────────── ADMIN: YANGI SERIAL YARATISH (FSM) ───────────────────────

@dp.callback_query(F.data == "admin_create_series", IsAdmin())
async def cb_create_series_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    next_code = await db.get_next_code()
    await state.update_data(code=next_code)
    await state.set_state(AddSeriesStates.waiting_title)
    await safe_edit_text(
        call,
        f"📺 <b>Yangi serial yaratish</b>\n\n"
        f"🔢 Ushbu serial uchun avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>1-qadam:</b> Serial nomini kiriting:\n"
        f"<i>Misol: Qashqirlar Makoni</i>\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
    )


@dp.message(AddSeriesStates.waiting_title, IsAdmin())
async def fsm_series_title(message: Message, state: FSMContext) -> None:
    if not message.text:
        await message.answer("❌ Iltimos, serial nomini matn ko'rinishida kiriting!")
        return
    title = message.text.strip()
    await state.update_data(title=title)
    data = await state.get_data()
    if data.get("is_cartoon"):
        await state.update_data(genre="Multfilm")
        await state.set_state(AddSeriesStates.waiting_poster)
        await message.answer(
            f"✅ Janr: <b>Multfilm</b>\n\n"
            f"<b>2-qadam:</b> Multfilm rasmini (posterini) yuboring 👇\n\n"
            f"<i>(Agar rasm qo'ymoqchi bo'lmasangiz, /skip deb yozing)</i>"
        )
        return
    await state.set_state(AddSeriesStates.waiting_genre)
    await message.answer(
        "<b>2-qadam:</b> Serial janrini kiriting:\n"
        "<i>Misol: Jangari, Kriminal, Drama</i>"
    )


@dp.message(AddSeriesStates.waiting_genre, IsAdmin())
async def fsm_series_genre(message: Message, state: FSMContext) -> None:
    if not message.text:
        await message.answer("❌ Iltimos, serial janrini matn ko'rinishida kiriting!")
        return
    genre = message.text.strip()
    await state.update_data(genre=genre)
    await state.set_state(AddSeriesStates.waiting_poster)
    await message.answer(
        "<b>3-qadam:</b> Serial rasmini (posterni) yuboring 👇\n\n"
        "<i>(Agar rasm qo'ymoqchi bo'lmasangiz, /skip deb yozing)</i>"
    )


@dp.message(AddSeriesStates.waiting_poster, IsAdmin(), F.photo)
async def fsm_series_poster_photo(message: Message, state: FSMContext) -> None:
    poster_id = message.photo[-1].file_id
    data = await state.get_data()
    await state.clear()

    success = await db.add_series(
        code=data["code"],
        title=data["title"],
        genre=data["genre"],
        poster_file_id=poster_id,
    )
    if success:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=f"➕ Qismlarni yuklash ({data['title']})", callback_data=f"sel_ser_{data['code']}"))
        builder.row(InlineKeyboardButton(text="⚙️ Admin Panel", callback_data="admin_panel"))
        await message.answer_photo(
            photo=poster_id,
            caption=(
                f"✅ <b>Yangi serial yaratildi va rasmi o'rnatildi!</b>\n\n"
                f"📺 <b>Nomi:</b> {data['title']}\n"
                f"🔢 <b>Kodi:</b> <code>{data['code']}</code>\n"
                f"🎭 <b>Janr:</b> {data['genre']}\n\n"
                f"Endi quyidagi tugma orqali qismlarini yuklashingiz mumkin 👇"
            ),
            reply_markup=builder.as_markup(),
        )
    else:
        await message.answer("❌ Xatolik yuz berdi. Qayta urinib ko'ring.", reply_markup=back_to_admin_kb())


@dp.message(AddSeriesStates.waiting_poster, IsAdmin(), Command("skip"))
async def fsm_series_poster_skip(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()

    success = await db.add_series(
        code=data["code"],
        title=data["title"],
        genre=data["genre"],
        poster_file_id=None,
    )
    if success:
        await message.answer(
            f"✅ <b>Yangi serial muvaffaqiyatli yaratildi (rasmsiz)!</b>\n\n"
            f"📺 <b>Nomi:</b> {data['title']}\n"
            f"🔢 <b>Kodi:</b> <code>{data['code']}</code>\n"
            f"🎭 <b>Janr:</b> {data['genre']}\n\n"
            f"Keyinchalik '🖼️ Serialga rasm qo'yish' orqali ham rasm qo'yishingiz mumkin.",
            reply_markup=admin_panel_kb(),
        )
    else:
        await message.answer("❌ Xatolik yuz berdi. Qayta urinib ko'ring.", reply_markup=back_to_admin_kb())


@dp.message(AddSeriesStates.waiting_poster, IsAdmin())
async def fsm_series_poster_invalid(message: Message) -> None:
    await message.answer("❌ Iltimos, rasm (foto) yuboring yoki o'tkazib yuborish uchun /skip yozing!")


# ─────────────────────── ADMIN: SERIALGA RASM QO'YISH (FSM) ───────────────────────

@dp.callback_query(F.data == "admin_set_poster", IsAdmin())
async def cb_set_poster_start(call: CallbackQuery, state: FSMContext) -> None:
    series_list = await db.get_all_series()
    if not series_list:
        await call.message.edit_text("⚠️ Bazada seriallar yo'q!", reply_markup=back_to_admin_kb())
        return

    await state.set_state(SetPosterStates.waiting_series_code)
    builder = InlineKeyboardBuilder()
    text = "🖼️ <b>Serialga rasm qo'yish</b>\n\nQaysi serialga rasm (poster) o'rnatmoqchisiz? Tanlang yoki kodini yozing:\n\n"
    for s in series_list:
        status_icon = "🖼️ Rasm bor" if s.get("poster_file_id") else "❌ Rasmsiz"
        text += f"• <code>{s['code']}</code> — <b>{s['title']}</b> ({status_icon})\n"
        builder.button(text=f"📺 {s['title']} ({s['code']})", callback_data=f"sel_post_{s['code']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="◀️ Admin Panel", callback_data="admin_panel"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("sel_post_"), IsAdmin())
async def cb_sel_post_series(call: CallbackQuery, state: FSMContext) -> None:
    code = int(call.data.split("_")[2])
    series = await db.get_series_by_code(code)
    if not series:
        await call.answer("Serial topilmadi!", show_alert=True)
        return

    await state.update_data(series_code=code, series_title=series["title"])
    await state.set_state(SetPosterStates.waiting_photo)
    await call.message.edit_text(
        f"📸 <b>{series['title']}</b> (Kodi: <code>{code}</code>)\n\n"
        f"Ushbu serial uchun rasmni (posterni) yuboring 👇\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


@dp.message(SetPosterStates.waiting_series_code, IsAdmin())
async def fsm_poster_code(message: Message, state: FSMContext) -> None:
    if not message.text or not message.text.strip().isdigit():
        await message.answer("❌ Iltimos, serial kodini raqam ko'rinishida yuboring!")
        return

    code = int(message.text.strip())
    series = await db.get_series_by_code(code)
    if not series:
        await message.answer(f"❌ <b>{code}</b> kodli serial topilmadi! Qayta kiriting:")
        return

    await state.update_data(series_code=code, series_title=series["title"])
    await state.set_state(SetPosterStates.waiting_photo)
    await message.answer(
        f"📸 <b>{series['title']}</b> (Kodi: <code>{code}</code>)\n\n"
        f"Ushbu serial uchun rasmni (posterni) yuboring 👇\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>"
    )


@dp.message(SetPosterStates.waiting_photo, IsAdmin(), F.photo)
async def fsm_poster_photo(message: Message, state: FSMContext) -> None:
    photo_id = message.photo[-1].file_id
    data = await state.get_data()
    series_code = data["series_code"]
    series_title = data["series_title"]
    await state.clear()

    await db.update_series_poster(series_code, photo_id)
    await message.answer_photo(
        photo=photo_id,
        caption=(
            f"✅ <b>{series_title}</b> serialiga rasm muvaffaqiyatli o'rnatildi!\n\n"
            f"Endi foydalanuvchilar <code>{series_code}</code> kodini yuborganda ushbu rasm va 10 tadan sahifalangan qismlar chiqadi."
        ),
        reply_markup=admin_panel_kb(),
    )


@dp.message(SetPosterStates.waiting_photo, IsAdmin())
async def fsm_poster_photo_wrong(message: Message) -> None:
    await message.answer("❌ Iltimos, rasm (foto) yuboring! Bekor qilish uchun /cancel yozing.")


# ─────────────────────── ADMIN: SERIALGA QISM QO'SHISH (FSM) ───────────────────────

episode_upload_lock = asyncio.Lock()


def format_episode_ranges(episodes: list[dict]) -> str:
    """[1, 2, 3, 5, 6] -> '1-3, 5-6'"""
    if not episodes:
        return "Hali qism yo'q"
    nums = sorted({e["episode_num"] for e in episodes if e["episode_num"] > 0})
    if not nums:
        return "Hali qism yo'q"
    ranges = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ", ".join(ranges)


def find_missing_ranges(episodes: list[dict]) -> str | None:
    """Mavjud qismlar orasidagi tushib qolgan oraliqlarni topadi (masalan: 15-37)."""
    if not episodes:
        return None
    nums = sorted({e["episode_num"] for e in episodes if e["episode_num"] > 0})
    if not nums or len(nums) == 1:
        return None
    max_num = nums[-1]
    missing = [x for x in range(1, max_num + 1) if x not in nums]
    if not missing:
        return None
    ranges = []
    start = prev = missing[0]
    for n in missing[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ", ".join(ranges)


async def enter_episode_upload_mode(target_message: Message, state: FSMContext, code: int, is_callback: bool = False) -> None:
    """Serial tanlangach, uzluksiz qism yuklash holatiga o'tkazadi."""
    series = await db.get_series_by_code(code)
    if not series:
        if is_callback:
            await target_message.answer(f"❌ <b>{code}</b> kodli serial topilmadi!")
        else:
            await target_message.answer(f"❌ <b>{code}</b> kodli serial topilmadi! Qayta kiriting:")
        return

    await state.update_data(series_code=code, series_title=series["title"])
    await state.set_state(AddEpisodeStates.waiting_video)

    episodes = await db.get_episodes(code)
    ranges_text = format_episode_ranges(episodes)
    missing_text = find_missing_ranges(episodes)
    next_ep = await db.get_next_episode_num(code)
    total = len(episodes)

    missing_notice = f"\n⚠️ <b>Yetishmayotgan qismlar:</b> {missing_text}\n" if missing_text else ""

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✅ Yuklashni tugatish", callback_data=f"finish_episodes_{code}"))

    text = (
        f"📺 Tanlangan serial: <b>{series['title']}</b> (Kodi: <code>{code}</code>)\n"
        f"📼 Mavjud qismlar: <b>{ranges_text}</b> (Jami: {total} ta){missing_notice}\n"
        f"▶️ <b>Navbatdagi kutilayotgan qism: {next_ep}-qism</b>\n\n"
        f"📥 <b>Videolarni yuboring (yoki kanaldan forward qiling)!</b>\n\n"
        f"<i>💡 Bot videolarni izohidan (1-qism, 2-qism...) avtomatik aniqlab saqlaydi. "
        f"Agar izoh bo'lmasa, navbatdagi yetishmayotgan ({next_ep}-qism...) qilib joylashtiradi!</i>\n\n"
        f"Yuklab bo'lgach, pastdagi <b>'✅ Yuklashni tugatish'</b> tugmasini bosing 👇"
    )

    if is_callback and not (target_message.photo or target_message.video or target_message.document):
        await target_message.edit_text(text, reply_markup=builder.as_markup())
    else:
        if is_callback:
            try:
                await target_message.delete()
            except Exception:
                pass
        await target_message.answer(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data == "admin_add_episode", IsAdmin())
async def cb_add_episode_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    series_list = await db.get_all_series()
    if not series_list:
        await safe_edit_text(
            call,
            "⚠️ Bazada hech qanday serial yo'q!\n"
            "Avval <b>'📺 Yangi serial yaratish'</b> tugmasi orqali serial yarating.",
            reply_markup=back_to_admin_kb(),
        )
        return

    await state.set_state(AddEpisodeStates.waiting_series_code)
    builder = InlineKeyboardBuilder()
    text = "➕ <b>Serialga qism qo'shish</b>\n\nQaysi serialga qism qo'shmoqchisiz? Quyidagilardan birini tanlang yoki kodini yuboring:\n\n"
    for s in series_list:
        text += f"• <code>{s['code']}</code> — <b>{s['title']}</b>\n"
        builder.button(text=f"📺 {s['title']} ({s['code']})", callback_data=f"sel_ser_{s['code']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="◀️ Admin Panel", callback_data="admin_panel"))

    await safe_edit_text(call, text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("sel_ser_"), IsAdmin())
async def cb_sel_series_for_ep(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    code = int(call.data.split("_")[2])
    await enter_episode_upload_mode(call.message, state, code, is_callback=True)


@dp.message(AddEpisodeStates.waiting_series_code, IsAdmin())
async def fsm_episode_series_code(message: Message, state: FSMContext) -> None:
    if not message.text or not message.text.strip().isdigit():
        await message.answer("❌ Iltimos, serial kodini raqam ko'rinishida yuboring!")
        return
    code = int(message.text.strip())
    await enter_episode_upload_mode(message, state, code, is_callback=False)


# Batch upload debounce tracking
batch_upload_tasks: dict[int, asyncio.Task] = {}
batch_upload_data: dict[int, list[dict]] = {}


async def _flush_batch_summary(chat_id: int, user_id: int, series_code: int, series_title: str) -> None:
    """Barcha forward qilingan videolar kelib bo'lgach (1.5s jimlikdan so'ng) umumiy hisobot yuboradi."""
    await asyncio.sleep(1.5)
    items = batch_upload_data.pop(user_id, [])
    batch_upload_tasks.pop(user_id, None)

    if not items:
        return

    episodes = await db.get_episodes(series_code)
    total = len(episodes)
    ranges_text = format_episode_ranges(episodes)
    missing_text = find_missing_ranges(episodes)

    new_eps = [i["ep_num"] for i in items if i["is_new"]]
    updated_eps = [i["ep_num"] for i in items if not i["is_new"]]

    lines = []
    lines.append(f"📥 <b>{len(items)} ta video muvaffaqiyatli qabul qilindi!</b>\n")
    if new_eps:
        lines.append(f"✅ <b>Yangi qo'shildi ({len(new_eps)} ta):</b> {format_episode_ranges([{'episode_num': x} for x in new_eps])}")
    if updated_eps:
        lines.append(f"🔄 <b>Yangilandi ({len(updated_eps)} ta):</b> {format_episode_ranges([{'episode_num': x} for x in updated_eps])}")

    lines.append(f"\n📼 <b>Bazada jami:</b> <b>{ranges_text}</b> (<b>{total} ta</b>)")
    if missing_text:
        lines.append(f"⚠️ <b>Yetishmayotgan qismlar:</b> <code>{missing_text}</code>")
        next_ep = await db.get_next_episode_num(series_code)
        lines.append(f"▶️ <b>Navbatdagi kutilayotgan:</b> {next_ep}-qism")
    else:
        lines.append("🎉 <i>Barcha qismlar to'liq saqlandi!</i>")

    if items:
        last_ep = items[-1]["ep_num"]
        deep_link = f"https://t.me/{BOT_USERNAME}?start=ep_{series_code}_{last_ep}"
        lines.append(f"\n🔗 <b>Kanal uchun havola ({last_ep}-qism):</b>\n<code>{deep_link}</code>")

    lines.append("\n▶️ Yana video tashlashingiz yoki tugatish tugmasini bosishingiz mumkin:")

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✅ Yuklashni tugatish", callback_data=f"finish_episodes_{series_code}"))

    try:
        await bot.send_message(chat_id=chat_id, text="\n".join(lines), reply_markup=builder.as_markup())
    except Exception as e:
        logger.warning(f"Failed to send batch summary: {e}")


@dp.message(AddEpisodeStates.waiting_video, IsAdmin(), F.video | F.document)
async def fsm_episode_video(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    series_code = data.get("series_code")
    series_title = data.get("series_title", "Serial")
    if not series_code:
        await message.answer("❌ Qaysi serialga yuklanayotgani aniqlanmadi. Qaytadan 'Serialga qism qo'shish'ni bosing.", reply_markup=admin_panel_kb())
        await state.clear()
        return

    # Video yoki Hujjat (fayl ko'rinishida yuborilgan video)
    if message.video:
        file_id = message.video.file_id
        filename = message.video.file_name or ""
    elif message.document:
        file_id = message.document.file_id
        filename = message.document.file_name or ""
    else:
        await message.answer("❌ Iltimos, video yoki video-fayl yuboring!")
        return

    caption = message.caption or ""

    # Kanaldan forward qilingan videoning izohidan yoki nomidan qismni aniqlash
    detected_ep = extract_episode_number(caption, filename)
    next_ep = await db.get_next_episode_num(series_code)
    episodes = await db.get_episodes(series_code)
    existing_nums = {e["episode_num"] for e in episodes}

    async with episode_upload_lock:
        if detected_ep is not None and detected_ep > 0:
            # Agar 1-qism deb aniqlansa, ammo bazada allaqachon ko'p qismlar bo'lsa (masalan 4-fasl 1-qism):
            if detected_ep in existing_nums and next_ep > 10 and detected_ep == 1:
                ep_num = next_ep
            else:
                ep_num = detected_ep
        else:
            ep_num = next_ep

        success, is_new = await db.add_episode(series_code, ep_num, file_id)

    # Debounce orqali yagona hisobot yuborish
    user_id = message.from_user.id
    if user_id not in batch_upload_data:
        batch_upload_data[user_id] = []
    batch_upload_data[user_id].append({
        "ep_num": ep_num,
        "is_new": is_new,
    })

    if user_id in batch_upload_tasks and not batch_upload_tasks[user_id].done():
        batch_upload_tasks[user_id].cancel()

    batch_upload_tasks[user_id] = asyncio.create_task(
        _flush_batch_summary(message.chat.id, user_id, series_code, series_title)
    )


@dp.callback_query((F.data == "finish_episodes") | F.data.startswith("finish_episodes_"), IsAdmin())
async def cb_finish_episodes(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    data = await state.get_data()
    series_code = data.get("series_code")
    series_title = data.get("series_title")

    if not series_code and call.data.startswith("finish_episodes_"):
        raw_code = call.data.split("_", 2)[2]
        if raw_code.isdigit():
            series_code = int(raw_code)

    await state.clear()

    if not series_code:
        await safe_edit_text(
            call,
            "✅ <b>Yuklash yakunlandi!</b>",
            reply_markup=admin_panel_kb(),
        )
        return

    if not series_title:
        series = await db.get_series_by_code(series_code)
        series_title = series["title"] if series else f"Serial {series_code}"

    episodes = await db.get_episodes(series_code)
    total = len(episodes)
    ranges_text = format_episode_ranges(episodes)
    missing_text = find_missing_ranges(episodes)

    missing_info = f"\n⚠️ <b>Yetishmayotgan qismlar:</b> {missing_text}" if missing_text else ""

    await safe_edit_text(
        call,
        f"🎉 <b>Qismlar yuklash yakunlandi!</b>\n\n"
        f"📺 Serial: <b>{series_title}</b> (Kodi: <code>{series_code}</code>)\n"
        f"📼 Mavjud qismlar: <b>{ranges_text}</b>\n"
        f"🔢 Jami qismlar soni: <b>{total}</b> ta{missing_info}\n\n"
        f"Foydalanuvchilar <code>{series_code}</code> kodini yuborib tomosha qilishlari mumkin.",
        reply_markup=admin_panel_kb(),
    )


@dp.message(AddEpisodeStates.waiting_video, IsAdmin())
async def fsm_episode_video_wrong(message: Message) -> None:
    await message.answer("❌ Iltimos, video yoki video-fayl yuboring! (Yuklashni to'xtatish uchun /cancel yoki tugmani bosing)")


pending_quick_videos: dict[int, list[dict]] = {}
quick_media_tasks: dict[int, asyncio.Task] = {}


async def _flush_quick_media_prompt(chat_id: int, user_id: int) -> None:
    """Bir nechta video forward qilinganda 1.5s kutib, bitta umumiy tanlov xabarini chiqaradi."""
    await asyncio.sleep(1.5)
    quick_media_tasks.pop(user_id, None)
    items = pending_quick_videos.get(user_id, [])
    if not items:
        return

    builder = InlineKeyboardBuilder()
    if len(items) == 1:
        builder.row(
            InlineKeyboardButton(text="🧸 Yangi Multfilm (1 qismli)", callback_data="quick_cartoon"),
            InlineKeyboardButton(text="🎬 Yangi Kino",               callback_data="quick_movie"),
        )
        builder.row(
            InlineKeyboardButton(text="📺 Serialga qism qo'shish",    callback_data="quick_series_list"),
        )
        text = (
            "📥 <b>Video qabul qilindi!</b>\n\n"
            "Ushbu videoni nima sifatida saqlamoqchisiz? Tanlang 👇"
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text=f"📺 Serialga qismlar qo'shish ({len(items)} ta)",
                callback_data="quick_series_list",
            ),
        )
        text = (
            f"📥 <b>{len(items)} ta video birdaniga qabul qilindi!</b>\n\n"
            f"Barchasini birga qaysi serialga qo'shmoqchisiz? Tanlang 👇"
        )
    builder.row(InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action"))

    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=builder.as_markup())
    except Exception as e:
        logger.warning(f"Quick media prompt xatolik: {e}")


@dp.message(StateFilter(None), IsAdmin(), F.video | F.document)
async def handle_unprompted_media(message: Message, state: FSMContext) -> None:
    file_id = message.video.file_id if message.video else message.document.file_id
    caption = message.caption or ""
    filename = message.document.file_name if message.document else ""
    user_id = message.from_user.id

    item = {
        "file_id": file_id,
        "caption": caption,
        "filename": filename,
    }

    task = quick_media_tasks.get(user_id)
    if task and not task.done():
        task.cancel()
        pending_quick_videos.setdefault(user_id, []).append(item)
    else:
        pending_quick_videos[user_id] = [item]

    quick_media_tasks[user_id] = asyncio.create_task(
        _flush_quick_media_prompt(message.chat.id, user_id)
    )


@dp.callback_query(F.data == "quick_cartoon", IsAdmin())
async def cb_quick_cartoon(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    user_id = call.from_user.id
    items = pending_quick_videos.pop(user_id, None)
    if not items:
        await call.answer("❌ Video ma'lumoti eskirgan, iltimos qaytadan yuboring!", show_alert=True)
        return
    info = items[0]

    await state.clear()
    next_code = await db.get_next_code()
    await state.update_data(
        video_file_id=info["file_id"],
        kino_kodi=next_code,
        is_cartoon=True,
    )
    await state.set_state(AddMovieStates.waiting_nomi)
    await call.message.edit_text(
        f"🧸 <b>Yangi multfilm (1 qismli)</b>\n\n"
        f"🔢 Avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>2-qadam:</b> Multfilm nomini kiriting:\n"
        f"<i>Misol: Shrek yoki Moana</i>\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


@dp.callback_query(F.data == "quick_movie", IsAdmin())
async def cb_quick_movie(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    user_id = call.from_user.id
    items = pending_quick_videos.pop(user_id, None)
    if not items:
        await call.answer("❌ Video ma'lumoti eskirgan, iltimos qaytadan yuboring!", show_alert=True)
        return
    info = items[0]

    await state.clear()
    next_code = await db.get_next_code()
    await state.update_data(
        video_file_id=info["file_id"],
        kino_kodi=next_code,
        is_cartoon=False,
    )
    await state.set_state(AddMovieStates.waiting_nomi)
    await call.message.edit_text(
        f"🎬 <b>Yangi kino</b>\n\n"
        f"🔢 Avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>2-qadam:</b> Kino nomini kiriting:\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
        reply_markup=back_to_admin_kb(),
    )


@dp.callback_query(F.data == "quick_series_list", IsAdmin())
async def cb_quick_series_list(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    user_id = call.from_user.id
    items = pending_quick_videos.get(user_id)
    if not items:
        await call.answer("❌ Video ma'lumoti eskirgan!", show_alert=True)
        return

    series_list = await db.get_all_series()
    if not series_list:
        await call.message.edit_text(
            "⚠️ Bazada hali birorta ham serial yo'q!\nAvval Admin Paneldan serial yarating.",
            reply_markup=back_to_admin_kb(),
        )
        return

    builder = InlineKeyboardBuilder()
    for s in series_list:
        builder.button(text=f"📺 {s['title']} ({s['code']})", callback_data=f"qser_{s['code']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="🔙 Orqaga", callback_data="cancel_action"))

    count_text = f"{len(items)} ta qism" if len(items) > 1 else "Ushbu qism"
    await call.message.edit_text(
        f"📺 <b>{count_text} qaysi serialga tegishli?</b>\n\n"
        "Serialni tanlang 👇",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.startswith("qser_"), IsAdmin())
async def cb_quick_series_selected(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    series_code = int(call.data.split("_")[1])
    user_id = call.from_user.id
    items = pending_quick_videos.get(user_id)
    if not items:
        await call.answer("❌ Video topilmadi!", show_alert=True)
        return

    if len(items) > 1:
        items = pending_quick_videos.pop(user_id, [])
        await call.message.edit_text(f"⏳ <b>{len(items)} ta video saqlanmoqda...</b>")

        new_eps: list[int] = []
        updated_eps: list[int] = []
        async with episode_upload_lock:
            for item in items:
                detected_ep = extract_episode_number(item["caption"], item["filename"])
                next_ep = await db.get_next_episode_num(series_code)
                episodes = await db.get_episodes(series_code)
                existing_nums = {e["episode_num"] for e in episodes}

                if detected_ep is not None and detected_ep > 0:
                    if detected_ep in existing_nums and next_ep > 10 and detected_ep == 1:
                        ep_num = next_ep
                    else:
                        ep_num = detected_ep
                else:
                    ep_num = next_ep

                success, is_new = await db.add_episode(series_code, ep_num, item["file_id"])
                if success:
                    if is_new:
                        new_eps.append(ep_num)
                    else:
                        updated_eps.append(ep_num)

        series = await db.get_series_by_code(series_code)
        title = series["title"] if series else f"Serial {series_code}"
        episodes = await db.get_episodes(series_code)
        ranges = format_episode_ranges(episodes)
        missing_text = find_missing_ranges(episodes)

        lines = [f"✅ <b>{title}</b> serialiga <b>{len(new_eps) + len(updated_eps)} ta</b> video saqlandi!\n"]
        if new_eps:
            lines.append(f"➕ <b>Yangi qo'shildi ({len(new_eps)} ta):</b> {format_episode_ranges([{'episode_num': x} for x in new_eps])}")
        if updated_eps:
            lines.append(f"🔄 <b>Yangilandi ({len(updated_eps)} ta):</b> {format_episode_ranges([{'episode_num': x} for x in updated_eps])}")
        lines.append(f"\n📼 <b>Bazada jami:</b> {ranges} (<b>{len(episodes)} ta</b>)")
        if missing_text:
            lines.append(f"⚠️ <b>Yetishmayotgan qismlar:</b> <code>{missing_text}</code>")

        await call.message.edit_text("\n".join(lines), reply_markup=back_to_admin_kb())
        return

    info = items[0]
    file_id = info["file_id"]
    caption = info["caption"]
    filename = info["filename"]

    # Qism raqamini aniqlash
    ep_num = extract_episode_number(caption, filename)
    next_ep = await db.get_next_episode_num(series_code)
    episodes = await db.get_episodes(series_code)
    existing_nums = {e["episode_num"] for e in episodes}

    if not ep_num or ep_num <= 0:
        ep_num = next_ep

    # Agar ep_num allaqachon mavjud bo'lsa va bu serialda bir nechta qism bo'lsa (masalan 4-fasl 1-qism):
    if ep_num in existing_nums and ep_num != next_ep:
        series = await db.get_series_by_code(series_code)
        title = series["title"] if series else f"Serial {series_code}"
        builder = InlineKeyboardBuilder()
        builder.button(
            text=f"▶️ {next_ep}-qism qilib saqlash (Yangi qism)",
            callback_data=f"save_qep_{series_code}_{next_ep}",
        )
        builder.button(
            text=f"🔄 Mavjud {ep_num}-qismni almashtirish",
            callback_data=f"save_qep_{series_code}_{ep_num}",
        )
        builder.adjust(1)
        builder.row(InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action"))

        await call.message.edit_text(
            f"⚠️ <b>{title}</b> serialida <b>{ep_num}-qism</b> allaqachon mavjud!\n\n"
            f"Videodan <b>{ep_num}-qism</b> deb aniqlandi (ehtimol yangi fasl).\n"
            f"Bazada navbatdagi kutilayotgan qism: <b>{next_ep}-qism</b>.\n\n"
            f"Ushbu video nechanchi qism qilib saqlansin?",
            reply_markup=builder.as_markup(),
        )
        return

    pending_quick_videos.pop(user_id, None)
    success, is_new = await db.add_episode(series_code, ep_num, file_id)
    series = await db.get_series_by_code(series_code)
    title = series["title"] if series else f"Serial {series_code}"

    if success:
        status = "qo'shildi" if is_new else "yangilandi"
        episodes = await db.get_episodes(series_code)
        ranges = format_episode_ranges(episodes)
        deep_link = f"https://t.me/{BOT_USERNAME}?start=ep_{series_code}_{ep_num}"
        await call.message.edit_text(
            f"✅ <b>{title}</b> serialiga <b>{ep_num}-qism</b> muvaffaqiyatli {status}!\n\n"
            f"📼 <b>Mavjud qismlar:</b> {ranges} ({len(episodes)} ta)\n\n"
            f"🔗 <b>Kanal uchun havola (@PostBot uchun):</b>\n"
            f"<code>{deep_link}</code>\n\n"
            f"<i>💡 Buni kanaldagi post tugmasiga havola (URL) qilib qo'ysangiz, odamlar bitta bosishda shu qismni oladi!</i>",
            reply_markup=back_to_admin_kb(),
        )
    else:
        await call.message.edit_text("❌ Qismni saqlashda xatolik yuz berdi.", reply_markup=back_to_admin_kb())


@dp.callback_query(F.data.startswith("save_qep_"), IsAdmin())
async def cb_save_quick_episode(call: CallbackQuery) -> None:
    await call.answer()
    parts = call.data.split("_")
    series_code = int(parts[2])
    ep_num = int(parts[3])
    user_id = call.from_user.id
    items = pending_quick_videos.pop(user_id, None)
    if not items:
        await call.answer("❌ Video ma'lumoti eskirgan!", show_alert=True)
        return

    file_id = items[0]["file_id"]
    success, is_new = await db.add_episode(series_code, ep_num, file_id)
    series = await db.get_series_by_code(series_code)
    title = series["title"] if series else f"Serial {series_code}"

    if success:
        status = "qo'shildi" if is_new else "yangilandi"
        episodes = await db.get_episodes(series_code)
        ranges = format_episode_ranges(episodes)
        deep_link = f"https://t.me/{BOT_USERNAME}?start=ep_{series_code}_{ep_num}"
        await call.message.edit_text(
            f"✅ <b>{title}</b> serialiga <b>{ep_num}-qism</b> muvaffaqiyatli {status}!\n\n"
            f"📼 <b>Mavjud qismlar:</b> {ranges} ({len(episodes)} ta)\n\n"
            f"🔗 <b>Kanal uchun havola (@PostBot uchun):</b>\n"
            f"<code>{deep_link}</code>\n\n"
            f"<i>💡 Buni kanaldagi post tugmasiga havola (URL) qilib qo'ysangiz, odamlar bitta bosishda shu qismni oladi!</i>",
            reply_markup=back_to_admin_kb(),
        )
    else:
        await call.message.edit_text("❌ Qismni saqlashda xatolik yuz berdi.", reply_markup=back_to_admin_kb())


# ─────────────────────── ADMIN: QISMLARNI TOZALASH ───────────────────────

@dp.callback_query(F.data == "admin_clear_episodes", IsAdmin())
async def cb_clear_episodes_start(call: CallbackQuery) -> None:
    series_list = await db.get_all_series()
    if not series_list:
        await call.message.edit_text("⚠️ Bazada seriallar yo'q!", reply_markup=back_to_admin_kb())
        return

    builder = InlineKeyboardBuilder()
    text = (
        "🗑️ <b>Serial qismlarini tozalash (qaytadan to'g'ri yuklash uchun)</b>\n\n"
        "Qaysi serialning qismlarini o'chirib, qaytadan to'g'ri tartibda yuklamoqchisiz? Tanlang:\n\n"
    )
    for s in series_list:
        ep_count = len(await db.get_episodes(s["code"]))
        text += f"• <code>{s['code']}</code> — <b>{s['title']}</b> ({ep_count} ta qism)\n"
        builder.button(text=f"🗑️ {s['title']} ({ep_count} ta)", callback_data=f"conf_clr_{s['code']}")
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text="◀️ Admin Panel", callback_data="admin_panel"))

    await call.message.edit_text(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("conf_clr_"), IsAdmin())
async def cb_confirm_clear_episodes(call: CallbackQuery) -> None:
    code = int(call.data.split("_")[2])
    series = await db.get_series_by_code(code)
    if not series:
        await call.answer("Serial topilmadi!", show_alert=True)
        return

    await db.clear_series_episodes(code)
    await call.message.edit_text(
        f"✅ <b>{series['title']}</b> (Kodi: <code>{code}</code>) ning barcha qismlari tozalandi!\n\n"
        f"Endi <b>'➕ Serialga qism qo'shish'</b> bo'limiga kirib, kanaldan videolarni forward qilib tashlasangiz, "
        f"bot har bir qismni izohidan (caption: 1-qism, 2-qism...) avtomatik o'qib, 100% to'g'ri tartibda saqlab oladi!",
        reply_markup=admin_panel_kb(),
    )


# ─────────────────────── ADMIN: KINO QO'SHISH (FSM) ───────────────────────

@dp.callback_query(F.data == "admin_add_movie", IsAdmin())
async def cb_add_movie_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    next_code = await db.get_next_code()
    await state.update_data(kino_kodi=next_code)
    await state.set_state(AddMovieStates.waiting_video)
    await safe_edit_text(
        call,
        f"🎬 <b>Yangi kino qo'shish</b>\n\n"
        f"🔢 Ushbu kino uchun avtomatik kod: <b>{next_code}</b>\n\n"
        f"<b>1-qadam:</b> Kino videosini yuboring 👇\n\n"
        f"<i>Bekor qilish uchun /cancel yozing</i>",
    )


@dp.message(AddMovieStates.waiting_video, IsAdmin(), F.video)
async def fsm_movie_video(message: Message, state: FSMContext) -> None:
    await state.update_data(video_file_id=message.video.file_id)
    await state.set_state(AddMovieStates.waiting_nomi)
    await message.answer("✅ Video qabul qilindi!\n\n<b>2-qadam:</b> Kino nomini kiriting:")


@dp.message(AddMovieStates.waiting_video, IsAdmin())
async def fsm_movie_video_invalid(message: Message) -> None:
    await message.answer("❌ Iltimos, video yuboring!")


@dp.message(AddMovieStates.waiting_nomi, IsAdmin())
async def fsm_movie_title(message: Message, state: FSMContext) -> None:
    nomi = message.text.strip()
    await state.update_data(nomi=nomi)
    data = await state.get_data()
    if data.get("is_cartoon"):
        await state.update_data(janri="Multfilm")
        await state.set_state(AddMovieStates.waiting_tili)
        await message.answer("✅ Janr: <b>Multfilm</b> deb belgilandi.\n\n<b>3-qadam:</b> Tilini kiriting (masalan: O'zbek):")
        return
    await state.set_state(AddMovieStates.waiting_janri)
    await message.answer("<b>4-qadam:</b> Janrini kiriting:")


@dp.message(AddMovieStates.waiting_janri, IsAdmin())
async def fsm_movie_genre(message: Message, state: FSMContext) -> None:
    await state.update_data(janri=message.text.strip())
    await state.set_state(AddMovieStates.waiting_tili)
    await message.answer("<b>5-qadam:</b> Tilini kiriting (masalan: O'zbek):")


@dp.message(AddMovieStates.waiting_tili, IsAdmin())
async def fsm_movie_lang(message: Message, state: FSMContext) -> None:
    await state.update_data(tili=message.text.strip())
    await state.set_state(AddMovieStates.waiting_sifat)
    await message.answer("<b>6-qadam:</b> Sifatini kiriting (masalan: 720p, 1080p):")


@dp.message(AddMovieStates.waiting_sifat, IsAdmin())
async def fsm_movie_quality(message: Message, state: FSMContext) -> None:
    await state.update_data(sifat=message.text.strip())
    data = await state.get_data()
    await state.set_state(AddMovieStates.confirm)
    await message.answer(
        f"📋 <b>Ma'lumotlarni tekshiring:</b>\n\n"
        f"🔢 Kod:   <code>{data['kino_kodi']}</code>\n"
        f"🎬 Nomi:  <b>{data['nomi']}</b>\n"
        f"🎭 Janr:  {data['janri']}\n"
        f"🌍 Til:   {data['tili']}\n"
        f"📺 Sifat: {data['sifat']}\n\n"
        f"Saqlashni tasdiqlaysizmi?",
        reply_markup=confirm_kb(),
    )


@dp.callback_query(AddMovieStates.confirm, F.data == "confirm_save", IsAdmin())
async def fsm_movie_confirm(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    ok = await db.add_movie(
        kino_kodi=data["kino_kodi"],
        nomi=data["nomi"],
        janri=data["janri"],
        tili=data["tili"],
        sifat=data["sifat"],
        video_file_id=data["video_file_id"],
    )
    if ok:
        deep_link = f"https://t.me/{BOT_USERNAME}?start=kino_{data['kino_kodi']}"
        await call.message.edit_text(
            f"✅ <b>{data['nomi']}</b> muvaffaqiyatli saqlandi! (Kod: <code>{data['kino_kodi']}</code>)\n\n"
            f"🔗 <b>Kanal uchun havola (@PostBot uchun):</b>\n"
            f"<code>{deep_link}</code>\n\n"
            f"<i>💡 Buni kanaldagi post ostidagi tugmaga havola qilib qo'ysangiz, odamlar bitta bosishda shu kinoni oladi (faqat homiy kanalga obuna bo'lgandagina)!</i>",
            reply_markup=back_to_admin_kb(),
        )
    else:
        await call.message.edit_text("❌ Bu kodli kino allaqachon mavjud!", reply_markup=back_to_admin_kb())


@dp.callback_query(F.data.startswith("admin_"))
async def cb_admin_actions_denied(call: CallbackQuery) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("❌ Ruxsat berilmagan! Faqat bot administratori uchun.", show_alert=True)


@dp.callback_query(F.data == "cancel_action")
async def cb_cancel_action(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.edit_text("❌ Bekor qilindi.", reply_markup=back_to_menu_kb())


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("❌ Jarayon bekor qilindi.", reply_markup=back_to_menu_kb())


# ─────────────────────── ASOSIY FUNKSIYA ───────────────────────

async def start_web_server() -> None:
    """Render.com Web Service uchun fon rejimida kichik HTTP server ishga tushiradi."""
    app = web.Application()

    async def handle_ping(request: web.Request) -> web.Response:
        return web.Response(text="Bot is running 24/7! 🚀", content_type="text/plain")

    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)

    port = int(os.getenv("PORT", "8080"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"Render Web Server ishga tushdi (port: {port})")


async def main() -> None:
    await db.create_tables()
    logger.info("Malumotlar bazasi tayyor.")

    # Kinolar va seriallarni operativ xotiraga yuklash (0.001s da tezkor javob qaytarish uchun)
    try:
        if hasattr(db, "preload_cache") and db.preload_cache:
            await db.preload_cache()
    except Exception as e:
        logger.warning(f"Keshni yuklashda ogohlantirish: {e}")

    # Render Web Service uchun port ochish
    try:
        await start_web_server()
    except Exception as e:
        logger.warning(f"Web serverni ishga tushirishda ogohlantirish: {e}")

    global BOT_USERNAME
    try:
        bot_info = await bot.get_me()
        if bot_info.username:
            BOT_USERNAME = bot_info.username
            logger.info(f"Bot username: @{BOT_USERNAME}")
    except Exception as e:
        logger.warning(f"bot.get_me() ogohlantirish: {e}")

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Bot ishga tushdi! Seriallar va kinolar qidirishga tayyor.")

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
