import asyncio
import os
from datetime import datetime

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
CITY = "Слуцк, Беларусь"
BASE_FARE = 3.0
PER_KM = 0.7
DB_PATH = "taxi.db"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
geolocator = Nominatim(user_agent="slutsk-taxi")

def is_admin(uid: int) -> bool:
    return ADMIN_ID != 0 and uid == ADMIN_ID

# ---------- БАЗА ----------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT,
                role TEXT DEFAULT 'passenger',
                is_online INTEGER DEFAULT 0,
                approved INTEGER DEFAULT 0
            )
        """)
        # если таблица уже была без approved — добавим колонку
        try:
            await db.execute("ALTER TABLE users ADD COLUMN approved INTEGER DEFAULT 0")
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
                status TEXT DEFAULT 'new',
                created_at TEXT,
                accepted_at TEXT,
                finished_at TEXT,
                canceled_at TEXT
            )
        """)
        await db.commit()

async def get_user(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE id = ?", (uid,))
        return await cur.fetchone()

async def ensure_user(uid, name):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id FROM users WHERE id = ?", (uid,))
        if not await cur.fetchone():
            await db.execute("INSERT INTO users (id, name) VALUES (?, ?)", (uid, name))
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

async def get_pending_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE role='driver' AND approved=0")
        return await cur.fetchall()

async def get_online_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE role='driver' AND is_online=1 AND approved=1")
        return await cur.fetchall()

async def create_order(data):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            INSERT INTO orders
            (passenger_id, from_addr, from_lat, from_lon, to_addr, to_lat, to_lon,
             distance_km, price, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
        """, (
            data["passenger_id"],
            data["from_addr"], data["from_lat"], data["from_lon"],
            data["to_addr"], data["to_lat"], data["to_lon"],
            data["distance_km"], data["price"],
            datetime.utcnow().isoformat(),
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
            "WHERE id = ?",
            (driver_id, datetime.utcnow().isoformat(), order_id)
        )
        await db.commit()
        return True

async def finish_order(order_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET status = 'done', finished_at = ? WHERE id = ?",
            (datetime.utcnow().isoformat(), order_id)
        )
        await db.commit()
        return True

async def cancel_order(order_id, passenger_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT status, passenger_id FROM orders WHERE id = ?", (order_id,))
        row = await cur.fetchone()
        if not row:
            return False
        status, pid = row
        if pid != passenger_id or status != "new":
            return False
        await db.execute(
            "UPDATE orders SET status = 'canceled', canceled_at = ? WHERE id = ?",
            (datetime.utcnow().isoformat(), order_id)
        )
        await db.commit()
        return True

async def user_orders(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE passenger_id = ? OR driver_id = ? "
            "ORDER BY id DESC LIMIT 10", (uid, uid)
        )
        return await cur.fetchall()

async def active_passenger_order(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM orders WHERE passenger_id = ? AND status IN ('new','accepted') "
            "ORDER BY id DESC LIMIT 1", (uid,)
        )
        return await cur.fetchone()

# ---------- ГЕО ----------
async def geocode_text(addr):
    def _sync():
        try:
            loc = geolocator.geocode(f"{addr}, {CITY}", timeout=10)
            if not loc:
                return None
            return (loc.latitude, loc.longitude, loc.address)
        except Exception:
            return None
    return await asyncio.to_thread(_sync)

async def reverse_geocode(lat, lon):
    def _sync():
        try:
            loc = geolocator.reverse((lat, lon), timeout=10, language="ru")
            if not loc:
                return f"{lat:.5f}, {lon:.5f}"
            return loc.address
        except Exception:
            return f"{lat:.5f}, {lon:.5f}"
    return await asyncio.to_thread(_sync)

def calc_price(a, b):
    dist = round(geodesic(a, b).kilometers, 2)
    return dist, round(BASE_FARE + PER_KM * dist, 2)

# ---------- КНОПКИ ----------
role_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Я пассажир"), KeyboardButton(text="Я водитель")]],
    resize_keyboard=True,
)

passenger_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Заказать такси")],
        [KeyboardButton(text="Мои заказы"), KeyboardButton(text="Профиль")],
    ],
    resize_keyboard=True,
)

driver_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Выйти на линию"), KeyboardButton(text="Уйти с линии")],
        [KeyboardButton(text="Мои поездки")],
    ],
    resize_keyboard=True,
)

admin_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Сводка"), KeyboardButton(text="Водители")],
        [KeyboardButton(text="Пассажиры"), KeyboardButton(text="Последние заказы")],
        [KeyboardButton(text="Заявки")],
    ],
    resize_keyboard=True,
)

location_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Отправить геопозицию", request_location=True)]],
    resize_keyboard=True,
)

confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="Подтвердить", callback_data="confirm:yes"),
     InlineKeyboardButton(text="Отмена", callback_data="confirm:no")],
])

def driver_order_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Принять", callback_data=f"accept:{order_id}"),
         InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{order_id}")],
    ])

def finish_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Завершить поездку", callback_data=f"finish:{order_id}")],
    ])

def cancel_kb(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отменить заказ", callback_data=f"cancel:{order_id}")],
    ])

def approve_kb(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подтвердить", callback_data=f"approve:{uid}"),
         InlineKeyboardButton(text="Отклонить", callback_data=f"decline:{uid}")],
    ])

# ---------- СОСТОЯНИЯ ----------
class OrderFlow(StatesGroup):
    from_addr = State()
    to_addr = State()
    confirm = State()

# ---------- ХЕНДЛЕРЫ ----------
@dp.message(CommandStart())
async def start(message: Message):
    await ensure_user(message.from_user.id, message.from_user.first_name or "user")
    if is_admin(message.from_user.id):
        await message.answer("Админ-панель.", reply_markup=admin_kb)
        return
    await message.answer("Кто ты?", reply_markup=role_kb)

@dp.message(Command("role"))
async def change_role(message: Message):
    await message.answer("Выбери роль:", reply_markup=role_kb)

@dp.message(F.text == "Я пассажир")
async def choose_passenger(message: Message):
    await set_role(message.from_user.id, "passenger")
    await set_approved(message.from_user.id, 0)
    await message.answer("Готово.", reply_markup=passenger_kb)

@dp.message(F.text == "Я водитель")
async def choose_driver(message: Message):
    await set_role(message.from_user.id, "driver")
    await set_approved(message.from_user.id, 0)
    await message.answer("Заявка отправлена админу. Жди подтверждения.")
    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"Новая заявка водителя:\n"
                f"Имя: {message.from_user.first_name}\n"
                f"ID: {message.from_user.id}\n"
                f"Username: @{message.from_user.username or '-'}",
                reply_markup=approve_kb(message.from_user.id),
            )
        except Exception:
            pass

@dp.callback_query(F.data.startswith("approve:"))
async def approve_driver(cb):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    uid = int(cb.data.split(":")[1])
    await set_approved(uid, 1)
    await cb.message.edit_text(f"Водитель {uid} подтверждён.")
    await cb.answer("Подтверждён")
    try:
        await bot.send_message(uid, "Ты подтверждён. Нажми «Выйти на линию».",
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
    await cb.message.edit_text(f"Водитель {uid} отклонён.")
    await cb.answer("Отклонён")
    try:
        await bot.send_message(uid, "Заявка отклонена.")
    except Exception:
        pass

@dp.message(F.text == "Заявки")
async def pending_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await get_pending_drivers()
    if not rows:
        await message.answer("Заявок нет.")
        return
    for r in rows:
        await message.answer(
            f"Заявка:\nИмя: {r['name']}\nID: {r['id']}",
            reply_markup=approve_kb(r["id"]),
        )

@dp.message(F.text == "Профиль")
async def profile(message: Message):
    u = await get_user(message.from_user.id)
    await message.answer(
        f"ID: {u['id']}\nИмя: {u['name']}\nРоль: {u['role']}\n"
        f"Подтверждён: {'да' if u['approved'] else 'нет'}"
    )

@dp.message(F.text == "Заказать такси")
async def start_order(message: Message, state: FSMContext):
    u = await get_user(message.from_user.id)
    if not u or u["role"] != "passenger":
        await message.answer("Сначала выбери роль пассажира: /role")
        return
    active = await active_passenger_order(message.from_user.id)
    if active:
        await message.answer(
            f"У тебя уже есть активный заказ #{active['id']}. Отмени его, если хочешь новый.",
            reply_markup=cancel_kb(active["id"]),
        )
        return
    await state.set_state(OrderFlow.from_addr)
    await message.answer("Откуда едем? Напиши адрес или отправь геопозицию.",
                         reply_markup=location_kb)

@dp.message(OrderFlow.from_addr, F.content_type == ContentType.LOCATION)
async def from_geo(message: Message, state: FSMContext):
    lat, lon = message.location.latitude, message.location.longitude
    addr = await reverse_geocode(lat, lon)
    await state.update_data(from_addr=addr, from_lat=lat, from_lon=lon)
    await state.set_state(OrderFlow.to_addr)
    await message.answer(f"Откуда: {addr}\n\nКуда едем?", reply_markup=location_kb)

@dp.message(OrderFlow.from_addr)
async def from_text(message: Message, state: FSMContext):
    g = await geocode_text(message.text)
    if not g:
        await message.answer("Не нашёл такой адрес в Слуцке. Попробуй точнее.")
        return
    lat, lon, full = g
    await state.update_data(from_addr=full, from_lat=lat, from_lon=lon)
    await state.set_state(OrderFlow.to_addr)
    await message.answer(f"Откуда: {full}\n\nКуда едем?", reply_markup=location_kb)

@dp.message(OrderFlow.to_addr, F.content_type == ContentType.LOCATION)
async def to_geo(message: Message, state: FSMContext):
    lat, lon = message.location.latitude, message.location.longitude
    addr = await reverse_geocode(lat, lon)
    await state.update_data(to_addr=addr, to_lat=lat, to_lon=lon)
    await show_price(message, state)

@dp.message(OrderFlow.to_addr)
async def to_text(message: Message, state: FSMContext):
    g = await geocode_text(message.text)
    if not g:
        await message.answer("Не нашёл такой адрес в Слуцке. Попробуй точнее.")
        return
    lat, lon, full = g
    await state.update_data(to_addr=full, to_lat=lat, to_lon=lon)
    await show_price(message, state)

async def show_price(message, state):
    data = await state.get_data()
    dist, price = calc_price(
        (data["from_lat"], data["from_lon"]),
        (data["to_lat"], data["to_lon"]),
    )
    await state.update_data(distance_km=dist, price=price)
    await state.set_state(OrderFlow.confirm)
    await message.answer(
        f"Откуда: {data['from_addr']}\n"
        f"Куда: {data['to_addr']}\n"
        f"Расстояние: {dist} км\n"
        f"Цена: {price} BYN\n\n"
        "Подтверждаешь заказ?",
        reply_markup=confirm_kb,
    )

@dp.callback_query(F.data == "confirm:no", OrderFlow.confirm)
async def cancel_confirm(cb, state: FSMContext):
    await state.clear()
    await cb.message.answer("Отменено.", reply_markup=passenger_kb)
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
    })
    await state.clear()
    await cb.message.answer(
        f"Заказ #{order_id} создан. Ищу водителя...",
        reply_markup=cancel_kb(order_id),
    )
    await cb.answer()
    await bot.send_message(cb.from_user.id, "Меню:", reply_markup=passenger_kb)
    for d in await get_online_drivers():
        try:
            await bot.send_message(
                d["id"],
                f"Новый заказ #{order_id}\n"
                f"Откуда: {data['from_addr']}\n"
                f"Куда: {data['to_addr']}\n"
                f"Расстояние: {data['distance_km']} км\n"
                f"Цена: {data['price']} BYN",
                reply_markup=driver_order_kb(order_id),
            )
        except Exception:
            pass

@dp.callback_query(F.data.startswith("cancel:"))
async def cancel_passenger_order(cb):
    order_id = int(cb.data.split(":")[1])
    ok = await cancel_order(order_id, cb.from_user.id)
    if not ok:
        await cb.answer("Нельзя отменить: водитель уже принял или это не твой заказ.",
                        show_alert=True)
        return
    await cb.message.edit_text(f"Заказ #{order_id} отменён.")
    await cb.answer("Отменено")
    for d in await get_online_drivers():
        try:
            await bot.send_message(d["id"], f"Заказ #{order_id} отменён пассажиром.")
        except Exception:
            pass

@dp.message(F.text == "Выйти на линию")
async def go_online(message: Message):
    u = await get_user(message.from_user.id)
    if not u or u["role"] != "driver":
        await message.answer("Сначала выбери роль водителя: /role")
        return
    if not u["approved"]:
        await message.answer("Ты ещё не подтверждён админом. Жди.")
        return
    await set_online(message.from_user.id, True)
    await message.answer("Ты на линии.")

@dp.message(F.text == "Уйти с линии")
async def go_offline(message: Message):
    await set_online(message.from_user.id, False)
    await message.answer("Ты не на линии.")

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
        f"Заказ #{order_id} принят.\n"
        f"Откуда: {order['from_addr']}\nКуда: {order['to_addr']}\n"
        f"Цена: {order['price']} BYN",
        reply_markup=finish_kb(order_id),
    )
    await cb.answer()
    try:
        await bot.send_message(order["passenger_id"],
                               f"Водитель принял заказ #{order_id}.")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("reject:"))
async def reject(cb):
    await cb.answer("Отклонено")
    await cb.message.delete()

@dp.callback_query(F.data.startswith("finish:"))
async def finish(cb):
    order_id = int(cb.data.split(":")[1])
    order = await get_order(order_id)
    if not order or order["driver_id"] != cb.from_user.id:
        await cb.answer("Это не твой заказ", show_alert=True)
        return
    await finish_order(order_id)
    await cb.message.edit_text(f"Заказ #{order_id} завершён.")
    await cb.answer()
    try:
        await bot.send_message(order["passenger_id"],
                               f"Поездка #{order_id} завершена.")
    except Exception:
        pass

@dp.message(F.text.in_({"Мои заказы", "Мои поездки"}))
async def my_orders(message: Message):
    rows = await user_orders(message.from_user.id)
    if not rows:
        await message.answer("Пока ничего нет.")
        return
    lines = [
        f"#{o['id']} [{o['status']}] {o['from_addr']} → {o['to_addr']} | {o['price']} BYN"
        for o in rows
    ]
    await message.answer("\n".join(lines))

# ---------- АДМИНКА ----------
async def build_summary():
    async with aiosqlite.connect(DB_PATH) as db:
        total_users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        drivers = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role='driver'")).fetchone())[0]
        approved = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role='driver' AND approved=1")).fetchone())[0]
        pending = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role='driver' AND approved=0")).fetchone())[0]
        passengers = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role='passenger'")).fetchone())[0]
        online = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role='driver' AND is_online=1 AND approved=1")).fetchone())[0]
        total_orders = (await (await db.execute("SELECT COUNT(*) FROM orders")).fetchone())[0]
        new_orders = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='new'")).fetchone())[0]
        accepted = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='accepted'")).fetchone())[0]
        done = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='done'")).fetchone())[0]
        canceled = (await (await db.execute(
            "SELECT COUNT(*) FROM orders WHERE status='canceled'")).fetchone())[0]
        revenue = (await (await db.execute(
            "SELECT COALESCE(SUM(price),0) FROM orders WHERE status='done'")).fetchone())[0]
    return (
        f"Сводка\n"
        f"Пользователей: {total_users}\n"
        f"Пассажиров: {passengers}\n"
        f"Водителей: {drivers} (подтверждено {approved}, заявок {pending}, на линии {online})\n\n"
        f"Заказов всего: {total_orders}\n"
        f"новых: {new_orders}\n"
        f"в работе: {accepted}\n"
        f"завершено: {done}\n"
        f"отменено: {canceled}\n"
        f"Выручка: {revenue:.2f} BYN"
    )

async def build_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT u.id, u.name, u.is_online, u.approved,
                   COUNT(o.id) AS accepted_cnt,
                   SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN o.status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN o.status='done' THEN o.price ELSE 0 END),0) AS earned
            FROM users u
            LEFT JOIN orders o ON o.driver_id = u.id
            WHERE u.role='driver'
            GROUP BY u.id
            ORDER BY done_cnt DESC
            LIMIT 20
        """)
        rows = await cur.fetchall()
    if not rows:
        return "Водителей нет."
    lines = ["Водители:"]
    for r in rows:
        status = "подтв" if r["approved"] else "заявка"
        online = "онлайн" if r["is_online"] else "оффлайн"
        lines.append(
            f"{status} {online} {r['name']} (id {r['id']}): "
            f"принял {r['accepted_cnt']}, завершил {r['done_cnt'] or 0}, "
            f"отмен {r['cancel_cnt'] or 0}, заработал {r['earned']:.2f} BYN"
        )
    return "\n".join(lines)

async def build_top():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT u.id, u.name,
                   COUNT(o.id) AS cnt,
                   SUM(CASE WHEN o.status='done' THEN 1 ELSE 0 END) AS done_cnt,
                   SUM(CASE WHEN o.status='canceled' THEN 1 ELSE 0 END) AS cancel_cnt,
                   COALESCE(SUM(CASE WHEN o.status='done' THEN o.price ELSE 0 END),0) AS spent
            FROM users u
            JOIN orders o ON o.passenger_id = u.id
            GROUP BY u.id
            ORDER BY cnt DESC
            LIMIT 15
        """)
        rows = await cur.fetchall()
    if not rows:
        return "Пассажиров с заказами нет."
    lines = ["Пассажиры:"]
    for i, r in enumerate(rows, 1):
        lines.append(
            f"{i}. {r['name']} (id {r['id']}): всего {r['cnt']}, завершено {r['done_cnt'] or 0}, "
            f"отмен {r['cancel_cnt'] or 0}, потратил {r['spent']:.2f} BYN"
        )
    return "\n".join(lines)

async def build_orders():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 20")
        rows = await cur.fetchall()
    if not rows:
        return "Заказов нет."
    lines = ["Последние заказы:"]
    for o in rows:
        lines.append(
            f"#{o['id']} [{o['status']}] {o['from_addr']} → {o['to_addr']} | "
            f"{o['price']} BYN | пасс {o['passenger_id']} | вод {o['driver_id'] or '-'}"
        )
    return "\n".join(lines)

@dp.message(Command("stats"))
async def stats_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_summary())

@dp.message(F.text == "Сводка")
async def stats_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_summary())

@dp.message(F.text == "Водители")
async def drivers_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_drivers())

@dp.message(F.text == "Пассажиры")
async def top_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_top())

@dp.message(F.text == "Последние заказы")
async def orders_btn(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(await build_orders())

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
    await message.answer(
        f"{u['name']} (id {uid})\n"
        f"Роль: {u['role']}, подтверждён: {'да' if u['approved'] else 'нет'}, "
        f"на линии: {'да' if u['is_online'] else 'нет'}\n"
        f"Как пассажир: заказов {p['cnt']}, заверш. {p['done_cnt'] or 0}, "
        f"отмен {p['cancel_cnt'] or 0}, потратил {p['spent']:.2f} BYN\n"
        f"Как водитель: принял {d['cnt']}, заверш. {d['done_cnt'] or 0}, "
        f"отменено пассажиром {d['cancel_cnt'] or 0}, заработал {d['earned']:.2f} BYN"
    )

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
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())