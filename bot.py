import asyncio
import os
import json
from datetime import datetime, timedelta

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ContentType,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from geopy.geocoders import Nominatim
from geopy.distance import geodesic

# ---------- НАСТРОЙКИ ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = "taxi.db"

DEFAULT_CITY = "Слуцк, Беларусь"
CITY_NAME = "Слуцк"

CITY_BASE = 5.0
CITY_PER_KM = 2.0
OUT_BASE = 6.0
OUT_PER_KM = 2.5

ORDER_TIMEOUT_SEC = 25

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
geolocator = Nominatim(user_agent="taxi-pro-bot")

def is_admin(uid: int) -> bool:
    return ADMIN_ID != 0 and uid == ADMIN_ID

def now_iso() -> str:
    return datetime.utcnow().isoformat()

def fmt_dt(s):
    if not s:
        return "-"
    try:
        return datetime.fromisoformat(s).strftime("%d.%m %H:%M")
    except Exception:
        return s

def fmt_dur(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    h, m = divmod(sec // 60, 60)
    return f"{h}ч {m}м" if h else f"{m}м"

def period_bounds(dt=None):
    dt = dt or datetime.utcnow()
    if dt.hour < 12:
        start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=12)
    else:
        start = dt.replace(hour=12, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=12)
    return start, end

def period_key(start):
    return start.strftime("%Y-%m-%d_%H%M")

# ---------- БАЗА ----------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT,
                username TEXT,
                role TEXT DEFAULT 'passenger',
                is_online INTEGER DEFAULT 0,
                approved INTEGER DEFAULT 0,
                rating REAL DEFAULT 5.0,
                rating_count INTEGER DEFAULT 0,
                car TEXT DEFAULT '',
                phone TEXT DEFAULT '',
                profile_filled INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        for ddl in [
            "ALTER TABLE users ADD COLUMN approved INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN rating REAL DEFAULT 5.0",
            "ALTER TABLE users ADD COLUMN rating_count INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN car TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN phone TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN username TEXT",
            "ALTER TABLE users ADD COLUMN created_at TEXT",
            "ALTER TABLE users ADD COLUMN profile_filled INTEGER DEFAULT 0",
        ]:
            try:
                await db.execute(ddl)
            except Exception:
                pass

        await db.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                passenger_id INTEGER,
                driver_id INTEGER,
                from_addr TEXT, from_lat REAL, from_lon REAL,
                to_addr TEXT, to_lat REAL, to_lon REAL,
                distance_km REAL, price REAL,
                payment TEXT DEFAULT 'cash',
                comment TEXT DEFAULT '',
                scheduled_at TEXT,
                status TEXT DEFAULT 'new',
                created_at TEXT,
                accepted_at TEXT,
                arrived_at TEXT,
                started_at TEXT,
                finished_at TEXT,
                canceled_at TEXT,
                cancel_by TEXT,
                cancel_reason TEXT,
                rating INTEGER,
                review TEXT,
                notified_drivers TEXT DEFAULT '[]'
            )
        """)
        for ddl in [
            "ALTER TABLE orders ADD COLUMN payment TEXT DEFAULT 'cash'",
            "ALTER TABLE orders ADD COLUMN comment TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN scheduled_at TEXT",
            "ALTER TABLE orders ADD COLUMN arrived_at TEXT",
            "ALTER TABLE orders ADD COLUMN cancel_by TEXT",
            "ALTER TABLE orders ADD COLUMN cancel_reason TEXT",
            "ALTER TABLE orders ADD COLUMN rating INTEGER",
            "ALTER TABLE orders ADD COLUMN review TEXT",
            "ALTER TABLE orders ADD COLUMN notified_drivers TEXT DEFAULT '[]'",
        ]:
            try:
                await db.execute(ddl)
            except Exception:
                pass

        await db.execute("""
            CREATE TABLE IF NOT EXISTS shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id INTEGER,
                started_at TEXT,
                ended_at TEXT,
                orders_done INTEGER DEFAULT 0,
                earned REAL DEFAULT 0,
                online INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_key TEXT UNIQUE,
                period_start TEXT,
                period_end TEXT,
                total_orders INTEGER DEFAULT 0,
                done_orders INTEGER DEFAULT 0,
                canceled_orders INTEGER DEFAULT 0,
                revenue REAL DEFAULT 0,
                avg_check REAL DEFAULT 0,
                drivers_json TEXT DEFAULT '[]',
                created_at TEXT
            )
        """)
        await db.commit()

# ---------- ПОЛЬЗОВАТЕЛИ ----------
async def get_user(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE id = ?", (uid,))
        return await cur.fetchone()

async def ensure_user(uid, name, username=None):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id FROM users WHERE id = ?", (uid,))
        if not await cur.fetchone():
            await db.execute(
                "INSERT INTO users (id, name, username, created_at) VALUES (?, ?, ?, ?)",
                (uid, name, username, now_iso()))
        else:
            await db.execute("UPDATE users SET name = ?, username = ? WHERE id = ?",
                             (name, username, uid))
        await db.commit()

async def set_role(uid, role):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
        await db.commit()

async def set_online(uid, online):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET is_online = ? WHERE id = ?",
                         (1 if online else 0, uid))
        await db.commit()

async def set_approved(uid, approved: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET approved = ?, is_online = 0 WHERE id = ?",
                         (approved, uid))
        await db.commit()

async def set_profile(uid, name, phone, car=""):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET name = ?, phone = ?, car = ?, profile_filled = 1 WHERE id = ?",
            (name, phone, car, uid))
        await db.commit()

async def add_rating(uid, score: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT rating, rating_count FROM users WHERE id = ?", (uid,))
        row = await cur.fetchone()
        if not row:
            return
        cnt = row["rating_count"] or 0
        rating = row["rating"] or 5.0
        new_cnt = cnt + 1
        new_rating = round((rating * cnt + score) / new_cnt, 2)
        await db.execute("UPDATE users SET rating = ?, rating_count = ? WHERE id = ?",
                         (new_rating, new_cnt, uid))
        await db.commit()

async def get_pending_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE role='driver' AND approved=0 AND profile_filled=1")
        return await cur.fetchall()

async def get_online_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE role='driver' AND is_online=1 AND approved=1")
        return await cur.fetchall()

# ---------- СМЕНЫ ----------
async def open_shift(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id FROM shifts WHERE driver_id = ? AND online = 1", (uid,))
        if await cur.fetchone():
            return
        await db.execute(
            "INSERT INTO shifts (driver_id, started_at, online) VALUES (?, ?, 1)",
            (uid, now_iso()))
        await db.commit()

async def close_shift(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM shifts WHERE driver_id = ? AND online = 1", (uid,))
        row = await cur.fetchone()
        if not row:
            return
        await db.execute(
            "UPDATE shifts SET ended_at = ?, online = 0 WHERE id = ?",
            (now_iso(), row["id"]))
        await db.commit()

async def get_current_shift(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM shifts WHERE driver_id = ? AND online = 1", (uid,))
        return await cur.fetchone()

async def bump_shift_order(driver_id, price):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, orders_done FROM shifts WHERE driver_id = ? AND online = 1", (driver_id,))
        row = await cur.fetchone()
        if not row:
            return None
        new_count = (row["orders_done"] or 0) + 1
        await db.execute(
            "UPDATE shifts SET orders_done = ?, earned = earned + ? WHERE id = ?",
            (new_count, price, row["id"]))
        await db.commit()
        return new_count

# ---------- ЗАКАЗЫ ----------
async def create_order(data):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            INSERT INTO orders
            (passenger_id, from_addr, from_lat, from_lon, to_addr, to_lat, to_lon,
             distance_km, price, payment, comment, scheduled_at, status, created_at,
             notified_drivers)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'cash', ?, ?, 'new', ?, '[]')
        """, (
            data["passenger_id"],
            data["from_addr"], data["from_lat"], data["from_lon"],
            data["to_addr"], data["to_lat"], data["to_lon"],
            data["distance_km"], data["price"],
            data.get("comment", ""),
            data.get("scheduled_at"),
            now_iso(),
        ))
        await db.commit()
        return cur.lastrowid

async def get_order(order_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        return await cur.fetchone()

async def accept_order(order_id, driver_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT status FROM orders WHERE id = ?", (order_id,))
        row = await cur.fetchone()
        if not row or row[0] != "new":
            return False
        await db.execute(
            "UPDATE orders SET driver_id = ?, status = 'accepted', accepted_at = ? "
            "WHERE id = ?", (driver_id, now_iso(), order_id))
        await db.commit()
        return True

async def set_order_status(order_id, status):
    async with aiosqlite.connect(DB_PATH) as db:
        field = {"arrived": "arrived_at", "in_progress": "started_at", "done": "finished_at"}.get(status)
        if field:
            await db.execute(f"UPDATE orders SET status = ?, {field} = ? WHERE id = ?",
                             (status, now_iso(), order_id))
        else:
            await db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        await db.commit()

async def cancel_order(order_id, passenger_id=None, driver_id=None, by="passenger", reason=""):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT status, passenger_id, driver_id FROM orders WHERE id = ?", (order_id,))
        row = await cur.fetchone()
        if not row:
            return False, "not_found"
        status, pid, did = row
        if status in ("done", "canceled"):
            return False, "closed"
        if passenger_id is not None and pid != passenger_id:
            return False, "not_owner"
        if driver_id is not None and did != driver_id:
            return False, "not_owner"
        await db.execute(
            "UPDATE orders SET status='canceled', canceled_at=?, cancel_by=?, cancel_reason=? "
            "WHERE id=?", (now_iso(), by, reason, order_id))
        await db.commit()
        return True, "ok"

async def rate_order(order_id, score, review=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET rating = ?, review = ? WHERE id = ?",
                         (score, review, order_id))
        await db.commit()

async def user_orders(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE passenger_id = ? OR driver_id = ? "
            "ORDER BY id DESC LIMIT 15", (uid, uid))
        return await cur.fetchall()

async def active_passenger_order(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE passenger_id = ? "
            "AND status IN ('new','accepted','arrived','in_progress') "
            "ORDER BY id DESC LIMIT 1", (uid,))
        return await cur.fetchone()

async def last_passenger_order(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE passenger_id = ? AND status='done' "
            "ORDER BY id DESC LIMIT 1", (uid,))
        return await cur.fetchone()

async def passenger_done_count(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM orders WHERE passenger_id = ? AND status='done'", (uid,))
        return (await cur.fetchone())[0]

async def update_notified(order_id, notified):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET notified_drivers = ? WHERE id = ?",
                         (json.dumps(notified), order_id))
        await db.commit()

async def pending_new_orders():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE status='new' ORDER BY id ASC")
        return await cur.fetchall()

# ---------- ГЕО ----------
def _looks_like_other_city(addr: str) -> bool:
    parts = [p.strip() for p in addr.split(",") if p.strip()]
    if len(parts) < 2:
        return False
    first = parts[0].lower()
    street_types = ("ул", "улица", "пр", "проспект", "пер", "переулок",
                    "пл", "площадь", "д", "дом", "мкр", "микрорайон",
                    "бульвар", "шоссе")
    return not any(first.startswith(t) for t in street_types)

def _in_slutsk(address: str) -> bool:
    if not address:
        return False
    return CITY_NAME.lower() in address.lower()

async def geocode_text(addr: str):
    other_city = _looks_like_other_city(addr)

    def _sync():
        try:
            if other_city:
                loc = geolocator.geocode(addr, timeout=10, addressdetails=True)
                if loc:
                    return (loc.latitude, loc.longitude, loc.address, False)
                return None
            loc = geolocator.geocode(f"{addr}, {DEFAULT_CITY}", timeout=10, addressdetails=True)
            if loc:
                return (loc.latitude, loc.longitude, loc.address, True)
            return None
        except Exception:
            return None

    return await asyncio.to_thread(_sync)

async def reverse_geocode(lat, lon):
    def _sync():
        try:
            loc = geolocator.reverse((lat, lon), timeout=10, language="ru")
            return loc.address if loc else f"{lat:.5f}, {lon:.5f}"
        except Exception:
            return f"{lat:.5f}, {lon:.5f}"
    return await asyncio.to_thread(_sync)

def is_out_of_town(from_addr: str, to_addr: str) -> bool:
    return not (_in_slutsk(from_addr) and _in_slutsk(to_addr))

def calc_price(a, b, from_addr="", to_addr=""):
    dist = round(geodesic(a, b).kilometers, 2)
    if is_out_of_town(from_addr, to_addr):
        price = round(OUT_BASE + OUT_PER_KM * dist, 2)
    else:
        price = round(CITY_BASE + CITY_PER_KM * dist, 2)
    return dist, price

def map_url(lat, lon):
    return f"https://yandex.ru/maps/?pt={lon},{lat}&z=17&l=map"

# ---------- КНОПКИ ----------
role_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="👤 Я пассажир"), KeyboardButton(text="🚗 Я водитель")]],
    resize_keyboard=True)

passenger_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚕 Заказать такси")],
        [KeyboardButton(text="📋 Мои заказы"), KeyboardButton(text="👤 Профиль")],
    ], resize_keyboard=True)

driver_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🟢 Выйти на линию"), KeyboardButton(text="🔴 Уйти с линии")],
        [KeyboardButton(text="📊 Моя смена"), KeyboardButton(text="📋 Мои поездки")],
        [KeyboardButton(text="👤 Профиль")],
    ], resize_keyboard=True)

admin_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📈 Сводка"), KeyboardButton(text="🚗 Водители")],
        [KeyboardButton(text="📅 Смены"), KeyboardButton(text="👥 Пассажиры")],
        [KeyboardButton(text="🧾 Отчёт 12ч"), KeyboardButton(text="🗂 Архив")],
        [KeyboardButton(text="📋 Последние заказы"), KeyboardButton(text="📝 Заявки")],
    ], resize_keyboard=True)

location_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📍 Отправить геопозицию", request_location=True)]],
    resize_keyboard=True)

when_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="⏱ Сейчас", callback_data="when:now")],
    [InlineKeyboardButton(text="🕒 Через 15 мин", callback_data="when:15")],
    [InlineKeyboardButton(text="🕓 Через 30 мин", callback_data="when:30")],
])

confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="✅ Подтвердить", callback_data="confirm:yes"),
     InlineKeyboardButton(text="❌ Отмена", callback_data="confirm:no")],
])

def driver_order_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принять", callback_data=f"accept:{order_id}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject:{order_id}")],
    ])

def driver_stage_kb(order_id, stage):
    if stage == "accepted":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📍 Я на месте", callback_data=f"arrived:{order_id}")],
        ])
    if stage == "arrived":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="▶️ Начать поездку", callback_data=f"start:{order_id}")],
        ])
    if stage == "in_progress":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏁 Завершить поездку", callback_data=f"finish:{order_id}")],
        ])
    return None

def cancel_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"cancel:{order_id}")],
        [InlineKeyboardButton(text="🗺 Карта", callback_data=f"map:{order_id}")],
    ])

def rate_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="1", callback_data=f"rate:{order_id}:1"),
         InlineKeyboardButton(text="2", callback_data=f"rate:{order_id}:2"),
         InlineKeyboardButton(text="3", callback_data=f"rate:{order_id}:3"),
         InlineKeyboardButton(text="4", callback_data=f"rate:{order_id}:4"),
         InlineKeyboardButton(text="5", callback_data=f"rate:{order_id}:5")],
    ])

def approve_kb(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"approve:{uid}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"decline:{uid}")],
    ])

def archive_nav_kb(rows, page):
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"arch:{page-1}"))
    if page < len(rows) - 1:
        buttons.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"arch:{page+1}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None

def repeat_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Повторить последний заказ", callback_data=f"repeat:{order_id}")],
    ])

# ---------- СОСТОЯНИЯ ----------
class OrderFlow(StatesGroup):
    from_addr = State()
    to_addr = State()
    when = State()
    comment = State()
    confirm = State()

class DriverProfile(StatesGroup):
    name = State()
    phone = State()
    car = State()

class PassengerProfile(StatesGroup):
    name = State()
    phone = State()

# ---------- ХЕНДЛЕРЫ ----------
@dp.message(CommandStart())
async def start(message: Message):
    await ensure_user(message.from_user.id, message.from_user.first_name or "user",
                      message.from_user.username)
    if is_admin(message.from_user.id):
        await message.answer("👑 Админ-панель.", reply_markup=admin_kb)
        return
    await message.answer("Кто ты?", reply_markup=role_kb)

@dp.message(Command("role"))
async def change_role(message: Message):
    await message.answer("Выбери роль:", reply_markup=role_kb)

@dp.message(F.text == "👤 Я пассажир")
async def choose_passenger(message: Message):
    await set_role(message.from_user.id, "passenger")
    await message.answer(
        "Готово. Можешь заказать такси.\n"
        "Профиль по желанию: /profile.",
        reply_markup=passenger_kb)

@dp.message(F.text == "🚗 Я водитель")
async def choose_driver(message: Message, state: FSMContext):
    u = await get_user(message.from_user.id)
    await set_role(message.from_user.id, "driver")
    if u and u["profile_filled"]:
        await message.answer(
            "Ты уже водитель. Анкета заполнена.\n"
            "Изменить: /edit_profile",
            reply_markup=driver_kb)
        return
    await state.set_state(DriverProfile.name)
    await message.answer("Анкета водителя.\n\n1/3. Как тебя зовут?")

@dp.message(DriverProfile.name)
async def drv_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text.strip())
    await state.set_state(DriverProfile.phone)
    await message.answer("2/3. Телефон для связи.")

@dp.message(DriverProfile.phone)
async def drv_phone(message: Message, state: FSMContext):
    await state.update_data(phone=message.text.strip())
    await state.set_state(DriverProfile.car)
    await message.answer("3/3. Марка и номер авто.")

@dp.message(DriverProfile.car)
async def drv_car(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await set_profile(message.from_user.id, data["name"], data["phone"], message.text.strip())
    await message.answer("📝 Анкета отправлена админу. Жди подтверждения.")
    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"📝 Заявка водителя:\n"
                f"Имя: {data['name']}\nТелефон: {data['phone']}\n"
                f"Авто: {message.text.strip()}\nID: {message.from_user.id}\n"
                f"Username: @{message.from_user.username or '-'}",
                reply_markup=approve_kb(message.from_user.id))
        except Exception:
            pass

@dp.message(Command("profile"))
async def profile_cmd(message: Message, state: FSMContext):
    u = await get_user(message.from_user.id)
    if not u:
        return
    if u["role"] == "driver":
        await message.answer(
            f"👤 Анкета водителя:\nИмя: {u['name']}\nТелефон: {u['phone'] or '-'}\n"
            f"Авто: {u['car'] or '-'}\n\nИзменить: /edit_profile")
        return
    await state.set_state(PassengerProfile.name)
    await message.answer("Профиль пассажира (по желанию).\n\n1/2. Как тебя зовут?")

@dp.message(PassengerProfile.name)
async def pas_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text.strip())
    await state.set_state(PassengerProfile.phone)
    await message.answer("2/2. Телефон (или «-», чтобы пропустить).")

@dp.message(PassengerProfile.phone)
async def pas_phone(message: Message, state: FSMContext):
    data = await state.get_data()
    phone = "" if message.text.strip() == "-" else message.text.strip()
    await state.clear()
    await set_profile(message.from_user.id, data["name"], phone)
    await message.answer("✅ Профиль сохранён.", reply_markup=passenger_kb)

@dp.message(Command("edit_profile"))
async def edit_profile(message: Message, state: FSMContext):
    u = await get_user(message.from_user.id)
    if not u:
        return
    if u["role"] == "driver":
        await state.set_state(DriverProfile.name)
        await message.answer("Заново.\n\n1/3. Как тебя зовут?")
    else:
        await state.set_state(PassengerProfile.name)
        await message.answer("Заново.\n\n1/2. Как тебя зовут?")

@dp.callback_query(F.data.startswith("approve:"))
async def approve_driver(cb):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    uid = int(cb.data.split(":")[1])
    u = await get_user(uid)
    if not u or not u["profile_filled"]:
        await cb.answer("Анкета не заполнена.", show_alert=True)
        return
    await set_approved(uid, 1)
    await cb.message.edit_text(f"✅ Водитель {uid} подтверждён.")
    await cb.answer("Подтверждён")
    try:
        await bot.send_message(uid, "✅ Ты подтверждён. Нажми «🟢 Выйти на линию».",
                               reply_markup=driver_kb)
    except Exception:
        pass

@dp.callback_query(F.data.startswith("decline:"))
async def decline_driver(cb):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    uid = int(cb.data.split(":")[1])
    await set_approved(uid, 0)
    await cb.message.edit_text(f"❌ Водитель {uid} отклонён.")
    await cb.answer("Отклонён")
    try:
        await bot.send_message(uid, "❌ Заявка отклонена.")
    except Exception:
        pass

@dp.message(F.text == "📝 Заявки")
async def pending_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await get_pending_drivers()
    if not rows:
        await message.answer("Заявок нет.")
        return
    for r in rows:
        await message.answer(
            f"📝 Заявка:\nИмя: {r['name']}\nТелефон: {r['phone'] or '-'}\n"
            f"Авто: {r['car'] or '-'}\nID: {r['id']}",
            reply_markup=approve_kb(r["id"]))

@dp.message(F.text == "👤 Профиль")
async def profile(message: Message):
    u = await get_user(message.from_user.id)
    await message.answer(
        f"👤 Профиль\nID: {u['id']}\nИмя: {u['name']}\nРоль: {u['role']}\n"
        f"Телефон: {u['phone'] or '-'}\n"
        f"Подтверждён: {'✅' if u['approved'] else '❌'}\n"
        f"Рейтинг: ⭐ {u['rating']:.2f} ({u['rating_count']})\n"
        f"Авто: {u['car'] or '-'}\n"
        f"Анкета: {'заполнена' if u['profile_filled'] else 'не заполнена'}\n"
        f"Изменить: /edit_profile")

# ---------- ПАССАЖИР ----------
@dp.message(F.text == "🚕 Заказать такси")
async def start_order(message: Message, state: FSMContext):
    u = await get_user(message.from_user.id)
    if not u or u["role"] != "passenger":
        await message.answer("Сначала выбери роль пассажира: /role")
        return
    active = await active_passenger_order(message.from_user.id)
    if active:
        await message.answer(
            f"⚠️ У тебя уже есть активный заказ #{active['id']} ({active['status']}).",
            reply_markup=cancel_kb(active["id"]))
        return
    last = await last_passenger_order(message.from_user.id)
    if last:
        await message.answer(
            f"Хочешь повторить последний заказ #{last['id']}?",
            reply_markup=repeat_kb(last["id"]))
        return
    await state.set_state(OrderFlow.from_addr)
    await message.answer(
        "📍 Откуда едем?\n\n"
        "Если в Слуцке — просто улица и дом.\n"
        "Пример: <b>ул. Ленина, 10</b>\n\n"
        "Если другой город — напиши город первым.\n"
        "Пример: <b>Солигорск, ул. Мира, 5</b>\n\n"
        "Или отправь геопозицию.",
        reply_markup=location_kb)

@dp.callback_query(F.data.startswith("repeat:"))
async def repeat_order(cb, state: FSMContext):
    active = await active_passenger_order(cb.from_user.id)
    if active:
        await cb.answer("У тебя уже есть активный заказ.", show_alert=True)
        return
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order:
        await cb.answer()
        return
    await state.update_data(
        from_addr=order["from_addr"], from_lat=order["from_lat"], from_lon=order["from_lon"],
        to_addr=order["to_addr"], to_lat=order["to_lat"], to_lon=order["to_lon"])
    await state.set_state(OrderFlow.when)
    await cb.message.edit_text("⏱ Когда подать машину?", reply_markup=when_kb)
    await cb.answer()

@dp.message(OrderFlow.from_addr, F.content_type == ContentType.LOCATION)
async def from_geo(message: Message, state: FSMContext):
    lat, lon = message.location.latitude, message.location.longitude
    addr = await reverse_geocode(lat, lon)
    await state.update_data(from_addr=addr, from_lat=lat, from_lon=lon)
    await state.set_state(OrderFlow.to_addr)
    await message.answer(f"📍 Откуда: {addr}\n\nКуда едем?", reply_markup=location_kb)

@dp.message(OrderFlow.from_addr)
async def from_text(message: Message, state: FSMContext):
    g = await geocode_text(message.text)
    if not g:
        await message.answer(
            "❌ Не нашёл адрес в Слуцке.\n"
            "Проверь улицу и дом (пример: <b>ул. Ленина, 10</b>).\n\n"
            "Если это <b>другой город</b> — напиши город первым:\n"
            "Пример: <b>Солигорск, ул. Мира, 5</b>.")
        return
    lat, lon, full, in_default = g
    await state.update_data(from_addr=full, from_lat=lat, from_lon=lon)
    await state.set_state(OrderFlow.to_addr)
    hint = "" if in_default else "\n🏙 Это вне Слуцка — поездка будет по загородному тарифу."
    await message.answer(f"📍 Откуда: {full}{hint}\n\nКуда едем?", reply_markup=location_kb)

@dp.message(OrderFlow.to_addr, F.content_type == ContentType.LOCATION)
async def to_geo(message: Message, state: FSMContext):
    lat, lon = message.location.latitude, message.location.longitude
    addr = await reverse_geocode(lat, lon)
    await state.update_data(to_addr=addr, to_lat=lat, to_lon=lon)
    await state.set_state(OrderFlow.when)
    await message.answer("⏱ Когда подать машину?", reply_markup=when_kb)

@dp.message(OrderFlow.to_addr)
async def to_text(message: Message, state: FSMContext):
    g = await geocode_text(message.text)
    if not g:
        await message.answer(
            "❌ Не нашёл адрес в Слуцке.\n"
            "Проверь улицу и дом (пример: <b>ул. 14 Партизан, 5</b>).\n\n"
            "Если это <b>другой город</b> — напиши город первым:\n"
            "Пример: <b>Солигорск, ул. Мира, 5</b>.")
        return
    lat, lon, full, in_default = g
    await state.update_data(to_addr=full, to_lat=lat, to_lon=lon)
    await state.set_state(OrderFlow.when)
    await message.answer("⏱ Когда подать машину?", reply_markup=when_kb)

@dp.callback_query(F.data.startswith("when:"), OrderFlow.when)
async def choose_when(cb, state: FSMContext):
    await state.update_data(when=cb.data.split(":")[1])
    await state.set_state(OrderFlow.comment)
    await cb.message.edit_text("💬 Комментарий водителю?\nНапиши текстом или «-».")
    await cb.answer()

@dp.message(OrderFlow.comment)
async def got_comment(message: Message, state: FSMContext):
    comment = "" if message.text.strip() == "-" else message.text.strip()
    data = await state.get_data()
    dist, price = calc_price(
        (data["from_lat"], data["from_lon"]),
        (data["to_lat"], data["to_lon"]),
        from_addr=data["from_addr"], to_addr=data["to_addr"])
    out = is_out_of_town(data["from_addr"], data["to_addr"])
    scheduled = None
    when_val = data.get("when")
    if when_val not in (None, "now"):
        try:
            scheduled = (datetime.utcnow() + timedelta(minutes=int(when_val))).isoformat()
        except Exception:
            scheduled = None
    await state.update_data(distance_km=dist, price=price, comment=comment,
                            scheduled_at=scheduled)
    await state.set_state(OrderFlow.confirm)
    when_txt = "Сейчас" if when_val in (None, "now") else f"Через {when_val} мин"
    tariff_txt = "🏙 По городу (5 + 2/км)" if not out else "🛣 Загородный (6 + 2.5/км)"
    await message.answer(
        f"🧾 Проверь заказ:\n\n"
        f"📍 Откуда: {data['from_addr']}\n📍 Куда: {data['to_addr']}\n"
        f"⏱ Когда: {when_txt}\n"
        f"💵 Оплата: наличные\n"
        f"🧮 Тариф: {tariff_txt}\n"
        f"📏 Расстояние: {dist} км\n💰 Цена: {price} BYN\n"
        f"💬 Комментарий: {comment or '-'}\n\nПодтверждаешь?",
        reply_markup=confirm_kb)

@dp.callback_query(F.data == "confirm:no", OrderFlow.confirm)
async def cancel_confirm(cb, state: FSMContext):
    await state.clear()
    await cb.message.answer("❌ Отменено.", reply_markup=passenger_kb)
    await cb.answer()

@dp.callback_query(F.data == "confirm:yes", OrderFlow.confirm)
async def confirm_order(cb, state: FSMContext):
    data = await state.get_data()
    order_id = await create_order({
        "passenger_id": cb.from_user.id,
        "from_addr": data["from_addr"],
        "from_lat": data["from_lat"], "from_lon": data["from_lon"],
        "to_addr": data["to_addr"],
        "to_lat": data["to_lat"], "to_lon": data["to_lon"],
        "distance_km": data["distance_km"], "price": data["price"],
        "comment": data.get("comment", ""),
        "scheduled_at": data.get("scheduled_at"),
    })
    await state.clear()
    await cb.message.answer(
        f"✅ Заказ #{order_id} создан. Ищу водителя...",
        reply_markup=cancel_kb(order_id))
    await cb.answer()
    await bot.send_message(cb.from_user.id, "Меню:", reply_markup=passenger_kb)
    await broadcast_order(order_id)

async def broadcast_order(order_id):
    order = await get_order(order_id)
    if not order or order["status"] != "new":
        return
    notified = json.loads(order["notified_drivers"] or "[]")
    drivers = await get_online_drivers()
    for d in drivers:
        if d["id"] in notified:
            continue
        try:
            await bot.send_message(
                d["id"],
                f"🚕 Новый заказ #{order_id}\n"
                f"📍 Откуда: {order['from_addr']}\n📍 Куда: {order['to_addr']}\n"
                f"💵 Оплата: наличные\n"
                f"📏 Расстояние: {order['distance_km']} км\n"
                f"💰 Цена: {order['price']} BYN\n"
                f"💬 Комментарий: {order['comment'] or '-'}\n\n"
                f"⏳ На принятие 25 секунд, потом уйдёт следующему.",
                reply_markup=driver_order_kb(order_id))
            notified.append(d["id"])
        except Exception:
            pass
    await update_notified(order_id, notified)

# ---------- АВТО-ПЕРЕДАЧА ЗАКАЗА (25 СЕКУНД) ----------
async def order_timeout_loop():
    while True:
        try:
            rows = await pending_new_orders()
            now = datetime.utcnow()
            for o in rows:
                base = o["created_at"]
                if o["scheduled_at"]:
                    try:
                        sched = datetime.fromisoformat(o["scheduled_at"])
                        base = sched.isoformat()
                    except Exception:
                        pass
                created = datetime.fromisoformat(base)
                if now - created > timedelta(seconds=ORDER_TIMEOUT_SEC):
                    await broadcast_order(o["id"])
        except Exception as e:
            print("order_timeout_loop error:", e)
        await asyncio.sleep(5)

# ---------- ОТМЕНА / КАРТА ----------
@dp.callback_query(F.data.startswith("cancel:"))
async def cancel_passenger_order(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order or order["passenger_id"] != cb.from_user.id:
        await cb.answer("Это не твой заказ.", show_alert=True)
        return
    if order["status"] != "new":
        await cb.answer("Водитель уже принял. Отмена через поддержку.", show_alert=True)
        return
    ok, _ = await cancel_order(order_id, passenger_id=cb.from_user.id, by="passenger")
    if not ok:
        await cb.answer("Нельзя отменить.", show_alert=True)
        return
    await cb.message.edit_text(f"❌ Заказ #{order_id} отменён.")
    await cb.answer("Отменено")
    notified = json.loads(order["notified_drivers"] or "[]")
    for did in notified:
        try:
            await bot.send_message(did, f"❌ Заказ #{order_id} отменён.")
        except Exception:
            pass

@dp.callback_query(F.data.startswith("map:"))
async def show_map(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if order and order["from_lat"] is not None:
        await cb.message.answer(
            f"🗺 Карта: {map_url(order['from_lat'], order['from_lon'])}",
            disable_web_page_preview=True)
    await cb.answer()

# ---------- ВОДИТЕЛЬ ----------
@dp.message(F.text == "🟢 Выйти на линию")
async def go_online(message: Message):
    u = await get_user(message.from_user.id)
    if not u or u["role"] != "driver":
        await message.answer("Сначала выбери роль водителя: /role")
        return
    if not u["profile_filled"]:
        await message.answer("Сначала заполни анкету: /profile")
        return
    if not u["approved"]:
        await message.answer("⏳ Жди подтверждения.")
        return
    await set_online(message.from_user.id, True)
    await open_shift(message.from_user.id)
    await message.answer("🟢 Ты на линии.")
    # разослать висящие новые заказы, которые этот водитель ещё не получал
    for o in await pending_new_orders():
        await broadcast_order(o["id"])

@dp.message(F.text == "🔴 Уйти с линии")
async def go_offline(message: Message):
    await set_online(message.from_user.id, False)
    await close_shift(message.from_user.id)
    await message.answer("🔴 Ты не на линии. Смена закрыта.")

@dp.message(F.text == "📊 Моя смена")
async def my_shift(message: Message):
    u = await get_user(message.from_user.id)
    if not u or u["role"] != "driver":
        await message.answer("Только для водителей.")
        return
    sh = await get_current_shift(message.from_user.id)
    if not sh:
        await message.answer("Смена не открыта.")
        return
    await message.answer(
        f"📊 Смена открыта: {fmt_dt(sh['started_at'])}\n"
        f"🚕 Заказов: {sh['orders_done']}\n💰 Заработал: {sh['earned']:.2f} BYN")

@dp.callback_query(F.data.startswith("accept:"))
async def accept(cb):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "driver" or not u["approved"]:
        await cb.answer("Ты не подтверждённый водитель.", show_alert=True)
        return
    order_id = int(cb.data.split(":")[1])
    ok = await accept_order(order_id, cb.from_user.id)
    if not ok:
        await cb.answer("Заказ уже недоступен.", show_alert=True)
        return
    order = await get_order(order_id)
    await cb.message.edit_text(
        f"✅ Заказ #{order_id} принят.\n"
        f"📍 Откуда: {order['from_addr']}\n📍 Куда: {order['to_addr']}\n"
        f"💰 Цена: {order['price']} BYN",
        reply_markup=driver_stage_kb(order_id, "accepted"))
    await cb.answer()
    try:
        await bot.send_message(
            order["passenger_id"],
            f"🚗 Водитель принял заказ #{order_id}.\n"
            f"Водитель: {u['name']}, ⭐ {u['rating']:.2f}\n"
            f"Авто: {u['car'] or '-'}\nТелефон: {u['phone'] or '-'}",
            reply_markup=cancel_kb(order_id))
    except Exception:
        pass

@dp.callback_query(F.data.startswith("reject:"))
async def reject(cb):
    await cb.answer("Отклонено")
    await cb.message.delete()

@dp.callback_query(F.data.startswith("arrived:"))
async def arrived(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order or order["driver_id"] != cb.from_user.id:
        await cb.answer("Не твой заказ", show_alert=True)
        return
    await set_order_status(order_id, "arrived")
    await cb.message.edit_text(f"📍 Заказ #{order_id}: ты на месте.",
                               reply_markup=driver_stage_kb(order_id, "arrived"))
    await cb.answer()
    try:
        await bot.send_message(order["passenger_id"], f"📍 Водитель на месте. Заказ #{order_id}.")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("start:"))
async def start_trip(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order or order["driver_id"] != cb.from_user.id:
        await cb.answer("Не твой заказ", show_alert=True)
        return
    await set_order_status(order_id, "in_progress")
    await cb.message.edit_text(f"▶️ Заказ #{order_id}: поездка началась.",
                               reply_markup=driver_stage_kb(order_id, "in_progress"))
    await cb.answer()
    try:
        await bot.send_message(order["passenger_id"], f"▶️ Поездка #{order_id} началась.")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("finish:"))
async def finish(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order or order["driver_id"] != cb.from_user.id:
        await cb.answer("Не твой заказ", show_alert=True)
        return
    await set_order_status(order_id, "done")
    shift_count = await bump_shift_order(cb.from_user.id, order["price"] or 0)
    await cb.message.edit_text(f"🏁 Заказ #{order_id} завершён. Спасибо!")
    await cb.answer()
    if shift_count and shift_count % 5 == 0:
        try:
            await bot.send_message(cb.from_user.id,
                                   f"🎉 {shift_count} заказов за смену! Так держать.")
        except Exception:
            pass
    try:
        await bot.send_message(
            order["passenger_id"],
            f"🏁 Поездка #{order_id} завершена. Спасибо, что выбрал нас!\nОцени водителя: ⭐",
            reply_markup=rate_kb(order_id))
    except Exception:
        pass

@dp.callback_query(F.data.startswith("rate:"))
async def rate(cb):
    _, oid, score = cb.data.split(":")
    order_id = int(oid)
    score = int(score)
    order = await get_order(order_id)
    if not order or order["passenger_id"] != cb.from_user.id:
        await cb.answer("Не твой заказ", show_alert=True)
        return
    await rate_order(order_id, score)
    if order["driver_id"]:
        await add_rating(order["driver_id"], score)
    await cb.message.edit_text(f"⭐ Спасибо! Оценка: {score}/5")
    await cb.answer()
    done_count = await passenger_done_count(cb.from_user.id)
    if done_count and done_count % 5 == 0:
        try:
            await bot.send_message(cb.from_user.id,
                                   f"🎁 {done_count} поездок! Спасибо, что с нами.")
        except Exception:
            pass

@dp.message(F.text.in_({"📋 Мои заказы", "📋 Мои поездки"}))
async def my_orders(message: Message):
    rows = await user_orders(message.from_user.id)
    if not rows:
        await message.answer("Пока ничего нет.")
        return
    lines = []
    for o in rows:
        role_txt = "пасс" if o["passenger_id"] == message.from_user.id else "вод"
        lines.append(
            f"#{o['id']} [{o['status']}] {o['from_addr']} → {o['to_addr']} | "
            f"{o['price']} BYN | {role_txt}")
    await message.answer("\n".join(lines))

# ---------- ОТЧЁТЫ 12ч ----------
async def build_period_report(start: datetime, end: datetime):
    s_iso = start.isoformat()
    e_iso = end.isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        total = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE created_at >= ? AND created_at < ?",
            (s_iso, e_iso))).fetchone())[0]
        done = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='done' AND created_at >= ? AND created_at < ?",
            (s_iso, e_iso))).fetchone())[0]
        canceled = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='canceled' AND created_at >= ? AND created_at < ?",
            (s_iso, e_iso))).fetchone())[0]
        revenue = (await (await db.execute(
            "SELECT COALESCE(SUM(price),0) FROM orders WHERE status='done' AND created_at >= ? AND created_at < ?",
            (s_iso, e_iso))).fetchone())[0]
        avg = (await (await db.execute(
            "SELECT COALESCE(AVG(price),0) FROM orders WHERE status='done' AND created_at >= ? AND created_at < ?",
            (s_iso, e_iso))).fetchone())[0]
        cur = await db.execute("""
            SELECT u.id, u.name,
                   COUNT(o.id) AS cnt,
                   SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN o.status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN o.status='done' THEN o.price ELSE 0 END),0) AS earned
            FROM users u
            LEFT JOIN orders o ON o.driver_id = u.id
                 AND o.created_at >= ? AND o.created_at < ?
            WHERE u.role='driver'
            GROUP BY u.id
            HAVING cnt > 0
            ORDER BY earned DESC
        """, (s_iso, e_iso))
        drivers = await cur.fetchall()
    lines = [
        f"🧾 Отчёт за 12 часов",
        f"📅 {start.strftime('%d.%m %H:%M')} → {end.strftime('%d.%m %H:%M')}", "",
        f"🚕 Заказов всего: {total}",
        f"🏁 Завершено: {done}",
        f"❌ Отменено: {canceled}",
        f"💰 Выручка: {revenue:.2f} BYN",
        f"🧾 Средний чек: {avg:.2f} BYN", "",
        "🚗 По водителям:",
    ]
    if not drivers:
        lines.append("   заказов не было")
    else:
        for r in drivers:
            lines.append(
                f"   • {r['name']} (id {r['id']}): принял {r['cnt']}, "
                f"завершил {r['done_cnt'] or 0}, отмен {r['cancel_cnt'] or 0}, "
                f"заработал {r['earned']:.2f} BYN")
    return "\n".join(lines), {
        "total_orders": total, "done_orders": done, "canceled_orders": canceled,
        "revenue": revenue, "avg_check": avg,
        "drivers": [dict(r) for r in drivers],
    }

async def save_report(start: datetime, end: datetime):
    _, data = await build_period_report(start, end)
    key = period_key(start)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id FROM reports WHERE period_key = ?", (key,))
        if await cur.fetchone():
            return
        await db.execute("""
            INSERT INTO reports (period_key, period_start, period_end,
                total_orders, done_orders, canceled_orders, revenue, avg_check,
                drivers_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (key, start.isoformat(), end.isoformat(),
              data["total_orders"], data["done_orders"], data["canceled_orders"],
              data["revenue"], data["avg_check"],
              json.dumps(data["drivers"], ensure_ascii=False),
              now_iso()))
        await db.commit()

async def get_reports_list():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM reports ORDER BY id DESC")
        return await cur.fetchall()

async def format_saved_report(r):
    drivers = json.loads(r["drivers_json"] or "[]")
    start = fmt_dt(r["period_start"])
    end = fmt_dt(r["period_end"])
    lines = [
        f"🗂 Архивный отчёт", f"📅 {start} → {end}", "",
        f"🚕 Заказов всего: {r['total_orders']}",
        f"🏁 Завершено: {r['done_orders']}",
        f"❌ Отменено: {r['canceled_orders']}",
        f"💰 Выручка: {r['revenue']:.2f} BYN",
        f"🧾 Средний чек: {r['avg_check']:.2f} BYN", "",
        "🚗 По водителям:",
    ]
    if not drivers:
        lines.append("   заказов не было")
    else:
        for d in drivers:
            lines.append(
                f"   • {d.get('name')} (id {d.get('id')}): "
                f"принял {d.get('cnt')}, завершил {d.get('done_cnt') or 0}, "
                f"отмен {d.get('cancel_cnt') or 0}, заработал {d.get('earned', 0):.2f} BYN")
    return "\n".join(lines)

@dp.message(F.text == "🧾 Отчёт 12ч")
async def report_current_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    start, end = period_bounds()
    text, _ = await build_period_report(start, end)
    await message.answer(text)

@dp.message(F.text == "🗂 Архив")
async def archive_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await get_reports_list()
    if not rows:
        await message.answer("Архив пуст.")
        return
    await send_archive_page(message, rows, 0)

async def send_archive_page(target, rows, page):
    if page < 0 or page >= len(rows):
        return
    r = rows[page]
    text = await format_saved_report(r)
    kb = archive_nav_kb(rows, page)
    if isinstance(target, Message):
        await target.answer(text, reply_markup=kb)
    else:
        await target.message.edit_text(text, reply_markup=kb)
        await target.answer()

@dp.callback_query(F.data.startswith("arch:"))
async def archive_page_cb(cb):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    page = int(cb.data.split(":")[1])
    rows = await get_reports_list()
    if not rows:
        await cb.answer("Архив пуст.", show_alert=True)
        return
    await send_archive_page(cb, rows, page)
    await cb.answer()

async def report_loop():
    while True:
        try:
            now = datetime.utcnow()
            start, _ = period_bounds(now)
            prev_start = start - timedelta(hours=12)
            await save_report(prev_start, start)
        except Exception as e:
            print("report_loop error:", e)
        await asyncio.sleep(300)

# ---------- АДМИНКА ----------
async def build_summary():
    async with aiosqlite.connect(DB_PATH) as db:
        total_users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        drivers = (await (await db.execute("SELECT COUNT(*) FROM users WHERE role='driver'")).fetchone())[0]
        approved = (await (await db.execute("SELECT COUNT(*) FROM users WHERE role='driver' AND approved=1")).fetchone())[0]
        pending = (await (await db.execute("SELECT COUNT(*) FROM users WHERE role='driver' AND approved=0 AND profile_filled=1")).fetchone())[0]
        passengers = (await (await db.execute("SELECT COUNT(*) FROM users WHERE role='passenger'")).fetchone())[0]
        online = (await (await db.execute("SELECT COUNT(*) FROM users WHERE role='driver' AND is_online=1 AND approved=1")).fetchone())[0]
        total_orders = (await (await db.execute("SELECT COUNT(*) FROM orders")).fetchone())[0]
        new_orders = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE status='new'")).fetchone())[0]
        accepted = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE status IN ('accepted','arrived','in_progress')")).fetchone())[0]
        done = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE status='done'")).fetchone())[0]
        canceled = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE status='canceled'")).fetchone())[0]
        revenue = (await (await db.execute("SELECT COALESCE(SUM(price),0) FROM orders WHERE status='done'")).fetchone())[0]
        avg = (await (await db.execute("SELECT COALESCE(AVG(price),0) FROM orders WHERE status='done'")).fetchone())[0]
    return (
        f"📈 Сводка (всё время)\n"
        f"👥 Пользователей: {total_users}\n"
        f"🧍 Пассажиров: {passengers}\n"
        f"🚗 Водителей: {drivers} (✅ {approved}, ⏳ {pending}, 🟢 {online})\n\n"
        f"🚕 Заказов всего: {total_orders}\n🆕 новых: {new_orders}\n"
        f"▶️ в работе: {accepted}\n🏁 завершено: {done}\n❌ отменено: {canceled}\n"
        f"💰 Выручка: {revenue:.2f} BYN\n🧾 Средний чек: {avg:.2f} BYN")

async def build_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT u.id, u.name, u.phone, u.is_online, u.approved, u.rating, u.car,
                   COUNT(o.id) AS accepted_cnt,
                   SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN o.status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN o.status='done' THEN o.price ELSE 0 END),0) AS earned,
                   (SELECT COUNT(*) FROM shifts s WHERE s.driver_id = u.id) AS shift_cnt,
                   (SELECT COALESCE(SUM(strftime('%s', s.ended_at) - strftime('%s', s.started_at)),0)
                    FROM shifts s WHERE s.driver_id = u.id AND s.ended_at IS NOT NULL) AS shift_sec
            FROM users u
            LEFT JOIN orders o ON o.driver_id = u.id
            WHERE u.role='driver'
            GROUP BY u.id
            ORDER BY done_cnt DESC
            LIMIT 30
        """)
        rows = await cur.fetchall()
    if not rows:
        return "Водителей нет."
    lines = ["🚗 Водители:"]
    for r in rows:
        st = "✅" if r["approved"] else "⏳"
        on = "🟢" if r["is_online"] else "🔴"
        lines.append(
            f"{st} {on} {r['name']} (id {r['id']}), тел: {r['phone'] or '-'}, "
            f"авто: {r['car'] or '-'}, ⭐ {r['rating']:.2f}\n"
            f"   📅 смен: {r['shift_cnt']}, ⏱ в сети: {fmt_dur(r['shift_sec'])}, "
            f"🚕 принял {r['accepted_cnt']}, 🏁 {r['done_cnt'] or 0}, "
            f"❌ {r['cancel_cnt'] or 0}, 💰 {r['earned']:.2f} BYN")
    return "\n".join(lines)

async def build_shifts():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT s.*, u.name FROM shifts s JOIN users u ON u.id = s.driver_id
            ORDER BY s.id DESC LIMIT 30
        """)
        rows = await cur.fetchall()
    if not rows:
        return "Смен нет."
    lines = ["📅 Смены (последние 30):"]
    for s in rows:
        dur = "-"
        if s["started_at"] and s["ended_at"]:
            try:
                a = datetime.fromisoformat(s["started_at"])
                b = datetime.fromisoformat(s["ended_at"])
                dur = fmt_dur((b - a).total_seconds())
            except Exception:
                pass
        lines.append(
            f"#{s['id']} {s['name']} (id {s['driver_id']}): "
            f"{fmt_dt(s['started_at'])} → {fmt_dt(s['ended_at'])}, "
            f"{dur}, 🚕 {s['orders_done']}, 💰 {s['earned']:.2f} BYN")
    return "\n".join(lines)

async def build_top():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT u.id, u.name, u.rating,
                   COUNT(o.id) AS cnt,
                   SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN o.status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN o.status='done' THEN o.price ELSE 0 END),0) AS spent
            FROM users u JOIN orders o ON o.passenger_id = u.id
            GROUP BY u.id ORDER BY cnt DESC LIMIT 15
        """)
        rows = await cur.fetchall()
    if not rows:
        return "Пассажиров с заказами нет."
    lines = ["👥 Пассажиры:"]
    for i, r in enumerate(rows, 1):
        lines.append(
            f"{i}. {r['name']} (id {r['id']}), ⭐ {r['rating']:.2f}: "
            f"🚕 {r['cnt']}, 🏁 {r['done_cnt'] or 0}, ❌ {r['cancel_cnt'] or 0}, "
            f"💰 {r['spent']:.2f} BYN")
    return "\n".join(lines)

async def build_orders():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 20")
        rows = await cur.fetchall()
    if not rows:
        return "Заказов нет."
    lines = ["📋 Последние заказы:"]
    for o in rows:
        lines.append(
            f"#{o['id']} [{o['status']}] {o['from_addr']} → {o['to_addr']} | "
            f"{o['price']} BYN | пасс {o['passenger_id']} | вод {o['driver_id'] or '-'}")
    return "\n".join(lines)

@dp.message(Command("stats"))
async def stats_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_summary())

@dp.message(F.text == "📈 Сводка")
async def stats_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_summary())

@dp.message(F.text == "🚗 Водители")
async def drivers_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_drivers())

@dp.message(F.text == "📅 Смены")
async def shifts_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_shifts())

@dp.message(F.text == "👥 Пассажиры")
async def top_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_top())

@dp.message(F.text == "📋 Последние заказы")
async def orders_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_orders())

@dp.message(Command("report"))
async def report_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    text = (await build_summary() + "\n\n" + await build_drivers() + "\n\n" + await build_shifts())
    await message.answer(text[:4000])

@dp.message(Command("user"))
async def user_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Формат: /user <id>")
        return
    try:
        uid = int(parts[1])
    except ValueError:
        await message.answer("ID должен быть числом.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        u = await (await db.execute("SELECT * FROM users WHERE id = ?", (uid,))).fetchone()
        if not u:
            await message.answer(f"Пользователь {uid} не найден.")
            return
        p = await (await db.execute("""
            SELECT COUNT(*) AS cnt,
                   SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN status='done' THEN price ELSE 0 END),0) AS spent
            FROM orders WHERE passenger_id = ?
        """, (uid,))).fetchone()
        d = await (await db.execute("""
            SELECT COUNT(*) AS cnt,
                   SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN status='done' THEN price ELSE 0 END),0) AS earned
            FROM orders WHERE driver_id = ?
        """, (uid,))).fetchone()
        shifts = await (await db.execute("""
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(orders_done),0) AS done_orders,
                   COALESCE(SUM(earned),0) AS earned
            FROM shifts WHERE driver_id = ?
        """, (uid,))).fetchone()
    await message.answer(
        f"👤 {u['name']} (id {uid})\n"
        f"Роль: {u['role']}, подтверждён: {'✅' if u['approved'] else '❌'}, "
        f"на линии: {'🟢' if u['is_online'] else '🔴'}\n"
        f"Телефон: {u['phone'] or '-'}\n"
        f"Рейтинг: ⭐ {u['rating']:.2f} ({u['rating_count']})\n"
        f"Авто: {u['car'] or '-'}\n"
        f"Анкета: {'заполнена' if u['profile_filled'] else 'не заполнена'}\n\n"
        f"Как пассажир: 🚕 {p['cnt']}, 🏁 {p['done_cnt'] or 0}, "
        f"❌ {p['cancel_cnt'] or 0}, 💰 {p['spent']:.2f} BYN\n"
        f"Как водитель: 🚕 {d['cnt']}, 🏁 {d['done_cnt'] or 0}, "
        f"❌ {d['cancel_cnt'] or 0}, 💰 {d['earned']:.2f} BYN\n"
        f"Смен: {shifts['cnt']}, заказов за смены: {shifts['done_orders']}, "
        f"заработано: {shifts['earned']:.2f} BYN")

# ---------- ВЕБ-СЕРВЕР ДЛЯ RENDER ----------
async def health(request):
    return web.Response(text="ok")

async def main():
    await init_db()

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    port = int(os.getenv("PORT", "10000"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"WEB SERVER STARTED ON PORT {port}")

    await bot.delete_webhook(drop_pending_updates=True)
    asyncio.create_task(report_loop())
    asyncio.create_task(order_timeout_loop())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())