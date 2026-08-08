import json
import asyncio
from datetime import datetime
import httpx
import aiosqlite
import logging
import re

# -------------------------
# Настройки
# -------------------------
TOKEN = ""
GROUP_ID = 239740663
API_VERSION = "5.131"
ADMIN_PASSWORD = "12345678"
OWNER_PASSWORD = "owner_secret_key"

BASE_URL = "https://api.vk.com/method/"
DB_PATH = "barber.db"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

user_sessions = {}

# -------------------------
# Вспомогательные функции
# -------------------------
def trim_label(slot_time: str, slot_comment: str, service_name: str = None) -> str:
    if service_name:
        base = f"{slot_time} {service_name} — "
    else:
        base = f"{slot_time} — "
    max_comment_len = 40 - len(base)
    if max_comment_len <= 0:
        return slot_time[:40]
    if len(slot_comment) <= max_comment_len:
        return base + slot_comment
    return base + slot_comment[:max_comment_len-1] + "…"

def is_valid_date(date_str: str) -> bool:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False

def is_valid_time(time_str: str) -> bool:
    m = re.match(r'^(\d{1,2}):(\d{2})$', time_str)
    if not m:
        return False
    h, m_val = int(m.group(1)), int(m.group(2))
    return 0 <= h <= 23 and 0 <= m_val <= 59

def fix_time(t_str: str) -> str:
    p = t_str.split(":")
    if len(p) != 2:
        return t_str
    return f"{p[0].zfill(2)}:{p[1].zfill(2)}"

def fix_date(d_str: str) -> str:
    p = d_str.split("-")
    if len(p) != 3:
        return d_str
    return f"{p[0].zfill(4)}-{p[1].zfill(2)}-{p[2].zfill(2)}"

def parse_slots_from_text(text: str, with_comment=True):
    lines = text.splitlines()
    slots = []
    for line in lines:
        line = line.strip()
        if line.startswith("/"):
            parts = line.split("слот ", 1)
            if len(parts) > 1:
                slot_str = "слот " + parts[1]
                parsed = _parse_single_slot(slot_str, with_comment)
                if parsed:
                    slots.append(parsed)
            continue
        if not line.startswith("слот "):
            continue
        parsed = _parse_single_slot(line, with_comment)
        if parsed:
            slots.append(parsed)
    return slots

def _parse_single_slot(line: str, with_comment=True):
    content = line[5:].strip()
    parts = content.split()
    if len(parts) < 2:
        return None
    date_pattern = re.compile(r'^\d{4}-\d{2}-\d{2}$')
    if date_pattern.match(parts[0]):
        date = fix_date(parts[0])
        time = fix_time(parts[1])
        if not (is_valid_date(date) and is_valid_time(time)):
            return None
        comment = " ".join(parts[2:]) if with_comment and len(parts) > 2 else ""
        service_name = None
    else:
        if len(parts) < 3:
            return None
        service_name = parts[0]
        date = fix_date(parts[1])
        time = fix_time(parts[2])
        if not (is_valid_date(date) and is_valid_time(time)):
            return None
        comment = " ".join(parts[3:]) if with_comment and len(parts) > 3 else ""
    return {"date": date, "time": time, "comment": comment, "service_name": service_name}

def make_kb_from_actions(actions):
    buttons = []
    for act in actions:
        btn = {
            "action": {
                "type": "callback",
                "label": act["label"],
                "payload": json.dumps(act.get("payload", {}), ensure_ascii=False)
            },
            "color": act.get("color", "primary")
        }
        buttons.append([btn])
    return {"one_time": False, "buttons": buttons}

async def send_message(client, peer_id, text, keyboard=None):
    url = BASE_URL + "messages.send"
    params = {
        "peer_id": peer_id,
        "message": text,
        "random_id": 0,
        "access_token": TOKEN,
        "v": API_VERSION,
    }
    if keyboard:
        params["keyboard"] = json.dumps(keyboard, ensure_ascii=False)
    try:
        resp = await client.post(url, params=params)
        data = resp.json()
        if "error" in data:
            logger.error("Ошибка VK: %s", data["error"])
    except Exception as e:
        logger.exception("Ошибка отправки сообщения: %s", e)

async def send_callback_answer(client, event_id, user_id, peer_id):
    url = BASE_URL + "messages.sendMessageEventAnswer"
    params = {
        "event_id": event_id,
        "user_id": user_id,
        "peer_id": peer_id,
        "access_token": TOKEN,
        "v": API_VERSION,
    }
    try:
        await client.post(url, params=params)
    except Exception as e:
        logger.exception("Ошибка ответа на callback: %s", e)

async def get_long_poll_server(client):
    url = BASE_URL + "groups.getLongPollServer"
    params = {"group_id": GROUP_ID, "access_token": TOKEN, "v": API_VERSION}
    resp = await client.get(url, params=params)
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"Ошибка получения Long Poll: {data['error']}")
    return data["response"]

async def fetch_user_name(client: httpx.AsyncClient, user_id: int):
    url = BASE_URL + "users.get"
    params = {"user_ids": user_id, "v": API_VERSION, "access_token": TOKEN}
    try:
        resp = await client.get(url, params=params)
        data = resp.json()
        if "error" not in data and data.get("response"):
            user = data["response"][0]
            return user.get("first_name"), user.get("last_name")
    except Exception as e:
        logger.exception("Ошибка получения пользователя %s: %s", user_id, e)
    return None, None

# -------------------------
# Инициализация БД
# -------------------------
async def init_db():
    async with aiosqlite.connect(DB_PATH, timeout=5.0) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER UNIQUE, role TEXT DEFAULT 'admin')")
        cursor = await db.execute("PRAGMA table_info(admins)")
        cols = [row[1] for row in await cursor.fetchall()]
        if "role" not in cols:
            await db.execute("ALTER TABLE admins ADD COLUMN role TEXT DEFAULT 'admin'")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedule (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                comment TEXT,
                client_id INTEGER DEFAULT NULL,
                service_id INTEGER DEFAULT NULL
            )
        """)
        cursor = await db.execute("PRAGMA table_info(schedule)")
        columns = [row[1] for row in await cursor.fetchall()]
        if "service_id" not in columns:
            await db.execute("ALTER TABLE schedule ADD COLUMN service_id INTEGER DEFAULT NULL")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                duration INTEGER DEFAULT 0,
                price REAL DEFAULT 0,
                description TEXT DEFAULT '',
                active INTEGER DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS clients (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                last_name TEXT
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_schedule_free ON schedule(date, time) WHERE client_id IS NULL"
        )

        cur = await db.execute("SELECT COUNT(*) FROM services")
        if (await cur.fetchone())[0] == 0:
            await db.execute("INSERT INTO services (name, active) VALUES (?, 1)", ("Стрижка",))
            await db.execute("UPDATE schedule SET service_id = (SELECT id FROM services WHERE name='Стрижка') WHERE service_id IS NULL")
            logger.info("Добавлена услуга по умолчанию 'Стрижка'")
        await db.commit()

# -------------------------
# Функции получения данных об услугах
# -------------------------
async def get_active_services(db):
    cursor = await db.execute("SELECT id, name FROM services WHERE active = 1")
    rows = await cursor.fetchall()
    return [{"id": row[0], "name": row[1]} for row in rows]

async def get_service_by_name(db, name):
    cursor = await db.execute("SELECT id FROM services WHERE LOWER(name) = LOWER(?) AND active = 1", (name,))
    row = await cursor.fetchone()
    return row[0] if row else None

async def get_service_name_by_id(db, service_id):
    if service_id is None:
        return None
    cursor = await db.execute("SELECT name FROM services WHERE id = ?", (service_id,))
    row = await cursor.fetchone()
    return row[0] if row else None

# Проверка наличия свободных слотов для услуги
async def service_has_free_slots(db, service_id):
    cursor = await db.execute(
        "SELECT 1 FROM schedule WHERE client_id IS NULL AND service_id = ? LIMIT 1",
        (service_id,)
    )
    return await cursor.fetchone() is not None

# -------------------------
# Функции отображения для пользователей и админов
# -------------------------
async def show_main_menu(client, peer_id, is_admin, is_owner=False):
    user_sessions.pop(peer_id, None)
    if is_owner:
        role_text = "🔐 Владелец"
        menu = [
            ("➕ Добавить слот", "cmd_add_slot"),
            ("📋 Список всех записей", "cmd_all_bookings"),
            ("🗓 Посмотреть свободные", "cmd_show_free"),
            ("🛠 Услуги", "cmd_manage_services")
        ]
    elif is_admin:
        role_text = "⚙ Администратор"
        menu = [
            ("➕ Добавить слот", "cmd_add_slot"),
            ("📋 Список всех записей", "cmd_all_bookings"),
            ("🗓 Посмотреть свободные", "cmd_show_free"),
            ("🛠 Услуги", "cmd_manage_services")
        ]
    else:
        role_text = "👤 Клиент"
        menu = [
            ("📅 Записаться", "cmd_book"),
            ("🗂 Мои записи", "cmd_my_bookings")
        ]
    text = f"{role_text} – выберите действие:"
    actions = [{"label": label, "payload": {"command": cmd}} for label, cmd in menu]
    actions.append({"label": "🔄 Обновить меню", "payload": {"command": "cmd_refresh_menu"}})
    await send_message(client, peer_id, text, keyboard=make_kb_from_actions(actions))

async def show_search_menu(client, peer_id, service_id=None, services_count=1):
    """Меню выбора способа поиска. Если services_count > 1, добавляем кнопку 'Назад к услугам'."""
    actions = [
        {"label": "Все свободные даты", "payload": {"command": "show_all_free", "service_id": service_id}},
        {"label": "Поиск по дате", "payload": {"command": "search_date", "service_id": service_id}},
        {"label": "Поиск по времени", "payload": {"command": "search_time", "service_id": service_id}},
        {"label": "Поиск по комментарию", "payload": {"command": "search_comment", "service_id": service_id}}
    ]
    if services_count > 1:
        actions.append({"label": "🔙 Назад к услугам", "payload": {"command": "back_to_services"}})
    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
    await send_message(client, peer_id, "🔍 Выберите способ поиска:", keyboard=make_kb_from_actions(actions))

async def show_free_dates(client, peer_id, db, service_id=None, time_filter=None, comment_filter=None, search_mode=False):
    """
    Показывает свободные даты. Если search_mode=True и дат нет, предлагает изменить критерии,
    иначе возвращает в главное меню или к выбору услуги.
    """
    query = "SELECT DISTINCT date FROM schedule WHERE client_id IS NULL"
    params = []
    if service_id is not None:
        query += " AND service_id = ?"
        params.append(service_id)
    if time_filter is not None:
        query += " AND time = ?"
        params.append(time_filter)
    if comment_filter is not None:
        query += " AND comment LIKE ?"
        params.append('%' + comment_filter + '%')
    query += " ORDER BY date"
    async with db.execute(query, params) as cursor:
        dates = [row[0] for row in await cursor.fetchall()]

    if not dates:
        await send_message(client, peer_id, "Извините, свободных дат по заданным критериям не найдено.")
        if search_mode:
            # Вернуться к поиску с теми же фильтрами
            await show_search_menu(client, peer_id, service_id)
        else:
            # Если была указана услуга, возвращаемся к ней, иначе в главное меню
            if service_id is not None:
                await send_message(client, peer_id, "Вернитесь к выбору услуги.", keyboard=make_kb_from_actions([
                    {"label": "🔙 К выбору услуги", "payload": {"command": "back_to_services"}}
                ]))
            else:
                async with db.execute("SELECT role FROM admins WHERE user_id = ?", (peer_id,)) as cur:
                    row = await cur.fetchone()
                is_admin = row is not None
                is_owner = is_admin and (row[0] == 'owner')
                await show_main_menu(client, peer_id, is_admin, is_owner)
        return

    MAX_DATES = 8
    if len(dates) > MAX_DATES:
        actions = []
        for i in range(0, len(dates), MAX_DATES):
            block = dates[i:i+MAX_DATES]
            start_date = block[0]
            end_date = block[-1]
            payload = {
                "command": "dates_block",
                "start_date": start_date,
                "end_date": end_date,
                "service_id": service_id,
                "search_time": time_filter,
                "search_comment": comment_filter
            }
            actions.append({"label": f"{start_date} – {end_date} ({len(block)} дат)", "payload": payload})
        if search_mode:
            actions.append({"label": "🔙 Назад", "payload": {"command": "back_to_search_menu", "service_id": service_id}})
        else:
            actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
        await send_message(client, peer_id, "📅 Выберите промежуток дат:", keyboard=make_kb_from_actions(actions))
        return

    actions = []
    for d in dates:
        payload = {
            "command": "date",
            "date": d,
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
        actions.append({"label": d, "payload": payload})
    if search_mode:
        actions.append({"label": "🔙 Назад к поиску", "payload": {"command": "back_to_search_menu", "service_id": service_id}})
    else:
        actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
    await send_message(client, peer_id, "📅 Выберите дату:", keyboard=make_kb_from_actions(actions))

async def show_dates_in_block(client, peer_id, db, start_date, end_date, service_id=None, time_filter=None, comment_filter=None):
    query = "SELECT DISTINCT date FROM schedule WHERE client_id IS NULL AND date >= ? AND date <= ?"
    params = [start_date, end_date]
    if service_id is not None:
        query += " AND service_id = ?"
        params.append(service_id)
    if time_filter is not None:
        query += " AND time = ?"
        params.append(time_filter)
    if comment_filter is not None:
        query += " AND comment LIKE ?"
        params.append('%' + comment_filter + '%')
    query += " ORDER BY date"
    async with db.execute(query, params) as cursor:
        dates = [row[0] for row in await cursor.fetchall()]
    if not dates:
        await send_message(client, peer_id, "В этом промежутке дат свободных слотов нет.")
        # Просто возвращаемся к списку блоков дат (без повторного show_free_dates)
        await show_free_dates(client, peer_id, db, service_id, time_filter, comment_filter, search_mode=(service_id is not None))
        return
    actions = []
    for d in dates:
        payload = {
            "command": "date",
            "date": d,
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
        actions.append({"label": d, "payload": payload})
    actions.append({
        "label": "🔙 К промежуткам дат",
        "payload": {
            "command": "back_to_dates_blocks",
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
    })
    await send_message(client, peer_id, f"📅 Даты {start_date} – {end_date}:", keyboard=make_kb_from_actions(actions))

async def show_time_blocks_for_date(client, peer_id, db, date_str, service_id=None, time_filter=None, comment_filter=None):
    query = "SELECT id, time, comment, service_id FROM schedule WHERE date = ? AND client_id IS NULL"
    params = [date_str]
    if service_id is not None:
        query += " AND service_id = ?"
        params.append(service_id)
    if time_filter is not None:
        query += " AND time = ?"
        params.append(time_filter)
    if comment_filter is not None:
        query += " AND comment LIKE ?"
        params.append('%' + comment_filter + '%')
    query += " ORDER BY time"
    async with db.execute(query, params) as cursor:
        slots = await cursor.fetchall()
    if not slots:
        await send_message(client, peer_id, f"😔 На {date_str} подходящих слотов нет.")
        await show_free_dates(client, peer_id, db, service_id, time_filter, comment_filter, search_mode=(service_id is not None))
        return
    if len(slots) <= 8:
        actions = []
        for slot_id, time, comment, sid in slots:
            sname = await get_service_name_by_id(db, sid)
            label = trim_label(time, comment, sname)
            payload = {
                "command": "book",
                "slot_id": slot_id,
                "service_id": service_id,
                "search_time": time_filter,
                "search_comment": comment_filter
            }
            actions.append({"label": label, "payload": payload})
        actions.append({
            "label": "🔙 Назад к датам",
            "payload": {
                "command": "back_to_dates",
                "service_id": service_id,
                "search_time": time_filter,
                "search_comment": comment_filter
            }
        })
        await send_message(client, peer_id, f"📅 {date_str}: свободные окна:", keyboard=make_kb_from_actions(actions))
        return
    block_size = 8
    actions = []
    for i in range(0, len(slots), block_size):
        block = slots[i:i+block_size]
        start_time = block[0][1]
        end_time = block[-1][1]
        payload = {
            "command": "block",
            "date": date_str,
            "start": start_time,
            "end": end_time,
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
        actions.append({"label": f"{start_time}–{end_time} ({len(block)} слотов)", "payload": payload})
    actions.append({
        "label": "🔙 Назад к датам",
        "payload": {
            "command": "back_to_dates",
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
    })
    await send_message(client, peer_id, f"📅 {date_str}: выберите промежуток времени:", keyboard=make_kb_from_actions(actions))

async def show_slots_in_block(client, peer_id, db, date_str, start_time, end_time, service_id=None, time_filter=None, comment_filter=None):
    query = "SELECT id, time, comment, service_id FROM schedule WHERE date = ? AND client_id IS NULL AND time >= ? AND time <= ?"
    params = [date_str, start_time, end_time]
    if service_id is not None:
        query += " AND service_id = ?"
        params.append(service_id)
    if time_filter is not None:
        query += " AND time = ?"
        params.append(time_filter)
    if comment_filter is not None:
        query += " AND comment LIKE ?"
        params.append('%' + comment_filter + '%')
    query += " ORDER BY time"
    async with db.execute(query, params) as cursor:
        slots = await cursor.fetchall()
    if not slots:
        await send_message(client, peer_id, "В этом промежутке все места уже заняты.")
        await show_time_blocks_for_date(client, peer_id, db, date_str, service_id, time_filter, comment_filter)
        return
    actions = []
    for slot_id, time, comment, sid in slots:
        sname = await get_service_name_by_id(db, sid)
        label = trim_label(time, comment, sname)
        payload = {
            "command": "book",
            "slot_id": slot_id,
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
        actions.append({"label": label, "payload": payload})
    actions.append({
        "label": "🔙 К промежуткам времени",
        "payload": {
            "command": "back_to_blocks",
            "date": date_str,
            "service_id": service_id,
            "search_time": time_filter,
            "search_comment": comment_filter
        }
    })
    await send_message(client, peer_id, f"🕒 {start_time}–{end_time}:", keyboard=make_kb_from_actions(actions))

async def book_slot(client, peer_id, db, slot_id, service_id=None):
    if service_id is not None:
        cur = await db.execute(
            "UPDATE schedule SET client_id = ? WHERE id = ? AND client_id IS NULL AND service_id = ?",
            (peer_id, slot_id, service_id)
        )
    else:
        cur = await db.execute(
            "UPDATE schedule SET client_id = ? WHERE id = ? AND client_id IS NULL",
            (peer_id, slot_id)
        )
    await db.commit()
    if cur.rowcount == 0:
        return False, None
    async with db.execute("SELECT user_id FROM clients WHERE user_id = ?", (peer_id,)) as ccur:
        exists = await ccur.fetchone()
    if not exists:
        first_name, last_name = await fetch_user_name(client, peer_id)
        if first_name:
            await db.execute("INSERT OR REPLACE INTO clients (user_id, first_name, last_name) VALUES (?, ?, ?)",
                             (peer_id, first_name, last_name))
            await db.commit()
    async with db.execute(
        "SELECT date, time, comment, service_id FROM schedule WHERE id = ?", (slot_id,)
    ) as cur2:
        row = await cur2.fetchone()
    return True, row

async def show_my_bookings(client, peer_id, db):
    async with db.execute(
        "SELECT id, date, time, comment, service_id FROM schedule WHERE client_id = ? ORDER BY date, time",
        (peer_id,)
    ) as cursor:
        bookings = await cursor.fetchall()
    if not bookings:
        await send_message(client, peer_id, "У вас пока нет активных записей.")
        async with db.execute("SELECT role FROM admins WHERE user_id = ?", (peer_id,)) as cur:
            row = await cur.fetchone()
        is_admin = row is not None
        is_owner = is_admin and (row[0] == 'owner')
        await show_main_menu(client, peer_id, is_admin, is_owner)
        return
    text = "🗂 Ваши записи:\n"
    actions = []
    for slot_id, date, time, comment, sid in bookings:
        sname = await get_service_name_by_id(db, sid)
        desc = f"{sname + ' — ' if sname else ''}{comment}" if comment else (sname or '')
        text += f"• {date} в {time} {desc}\n"
        actions.append({
            "label": f"❌ Отменить {date} {time}",
            "payload": {"command": "cancel", "slot_id": slot_id}
        })
    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
    await send_message(client, peer_id, text, keyboard=make_kb_from_actions(actions))

async def cancel_booking(client, peer_id, db, slot_id):
    cur = await db.execute(
        "UPDATE schedule SET client_id = NULL WHERE id = ? AND client_id = ?",
        (slot_id, peer_id)
    )
    await db.commit()
    if cur.rowcount == 0:
        await send_message(client, peer_id, "❌ Не удалось отменить запись.")
    else:
        await send_message(client, peer_id, "✅ Запись успешно отменена.")

# -------------------------
# Управление услугами (админ)
# -------------------------
async def show_manage_services(client, peer_id, db):
    services = await get_active_services(db)
    if not services:
        await send_message(client, peer_id, "Нет активных услуг.")
        actions = [
            {"label": "➕ Добавить услугу", "payload": {"command": "add_service_prompt"}},
            {"label": "🔙 Главное меню", "payload": {"command": "main_menu"}}
        ]
        await send_message(client, peer_id, "🛠 Управление услугами:", keyboard=make_kb_from_actions(actions))
        return
    text = "📋 Список услуг:\n"
    actions = []
    for s in services:
        text += f"• {s['name']} (ID: {s['id']})\n"
        actions.append({
            "label": f"🗑 Удалить {s['name']}",
            "payload": {"command": "delete_service", "service_id": s['id']}
        })
    actions.append({"label": "➕ Добавить услугу", "payload": {"command": "add_service_prompt"}})
    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
    await send_message(client, peer_id, text, keyboard=make_kb_from_actions(actions))

async def add_service_prompt(client, peer_id):
    await send_message(client, peer_id,
        "Для добавления услуги используйте команду:\n/addservice Название услуги\n\nПример: /addservice Стрижка")

async def delete_service(client, peer_id, db, service_id):
    await db.execute("UPDATE services SET active = 0 WHERE id = ?", (service_id,))
    await db.commit()
    await send_message(client, peer_id, f"✅ Услуга деактивирована.")
    await show_manage_services(client, peer_id, db)

# -------------------------
# Основной цикл
# -------------------------
async def main():
    await init_db()
    logger.info("База данных инициализирована.")

    async with httpx.AsyncClient(timeout=30.0) as client:
        lp = await get_long_poll_server(client)
        server, key, ts = lp["server"], lp["key"], lp["ts"]
        logger.info("Бот запущен. Long Poll server: %s", server)

        async with aiosqlite.connect(DB_PATH, timeout=5.0) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.commit()

            while True:
                try:
                    resp = await client.get(server, params={
                        "act": "a_check", "key": key, "ts": ts, "wait": 25,
                        "need_message_events": 1
                    })
                    updates = resp.json()

                    if "ts" in updates:
                        ts = updates["ts"]

                    if "failed" in updates:
                        code = updates["failed"]
                        if code in (1, 2, 3):
                            lp = await get_long_poll_server(client)
                            server, key, ts = lp["server"], lp["key"], lp["ts"]
                            continue
                        else:
                            logger.warning("Неизвестный код ошибки Long Poll: %s", code)
                            continue

                    for event in updates.get("updates", []):
                        if event.get("type") == "message_event":
                            obj = event["object"]
                            peer_id = obj["peer_id"]
                            user_id = obj["user_id"]
                            event_id = obj["event_id"]
                            payload_raw = obj.get("payload", "{}")

                            if isinstance(payload_raw, dict):
                                payload = payload_raw
                            elif isinstance(payload_raw, str):
                                try:
                                    payload = json.loads(payload_raw)
                                except Exception:
                                    payload = {}
                            else:
                                payload = {}

                            logger.info("CALLBACK от %s: payload=%s", user_id, payload)
                            await send_callback_answer(client, event_id, user_id, peer_id)

                            if not payload:
                                continue

                            async with db.execute("SELECT role FROM admins WHERE user_id = ?", (user_id,)) as cursor:
                                row = await cursor.fetchone()
                            is_admin = row is not None
                            is_owner = is_admin and (row[0] == 'owner')

                            cmd = payload.get("command", "")

                            # --- Управление услугами ---
                            if cmd == "cmd_manage_services":
                                if is_admin:
                                    await show_manage_services(client, user_id, db)
                                continue
                            if cmd == "add_service_prompt":
                                if is_admin:
                                    await add_service_prompt(client, user_id)
                                continue
                            if cmd == "delete_service":
                                if is_admin:
                                    service_id = payload.get("service_id")
                                    if service_id:
                                        await delete_service(client, user_id, db, int(service_id))
                                continue

                            # --- Процесс записи (клиент) ---
                            if cmd == "cmd_book":
                                services = await get_active_services(db)
                                if not services:
                                    await send_message(client, user_id, "К сожалению, сейчас нет доступных услуг.")
                                    await show_main_menu(client, user_id, is_admin, is_owner)
                                    continue
                                elif len(services) == 1:
                                    service_id = services[0]["id"]
                                    if not await service_has_free_slots(db, service_id):
                                        await send_message(client, user_id, "К сожалению, для этой услуги нет свободных слотов.")
                                        await show_main_menu(client, user_id, is_admin, is_owner)
                                    else:
                                        user_sessions[user_id] = {"service_id": service_id}
                                        await show_search_menu(client, user_id, service_id, services_count=1)
                                else:
                                    actions = [{"label": s["name"], "payload": {"command": "select_service", "service_id": s["id"]}} for s in services]
                                    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
                                    await send_message(client, user_id, "Выберите услугу:", keyboard=make_kb_from_actions(actions))
                                continue

                            if cmd == "select_service":
                                service_id = payload.get("service_id")
                                if not service_id:
                                    continue
                                if not await service_has_free_slots(db, service_id):
                                    await send_message(client, user_id, "Для выбранной услуги нет свободных слотов.")
                                    # Вернуться к выбору услуги
                                    services = await get_active_services(db)
                                    actions = [{"label": s["name"], "payload": {"command": "select_service", "service_id": s["id"]}} for s in services]
                                    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
                                    await send_message(client, user_id, "Выберите другую услугу:", keyboard=make_kb_from_actions(actions))
                                    continue
                                user_sessions[user_id] = {"service_id": service_id}
                                services = await get_active_services(db)
                                await show_search_menu(client, user_id, service_id, services_count=len(services))
                                continue

                            # --- Меню поиска ---
                            if cmd == "show_all_free":
                                service_id = payload.get("service_id")
                                await show_free_dates(client, user_id, db, service_id, search_mode=True)
                                continue

                            if cmd == "search_date":
                                user_sessions[user_id] = {"state": "awaiting_search_date", "service_id": payload.get("service_id")}
                                await send_message(client, user_id, "Введите дату в формате ГГГГ-ММ-ДД (или 'меню' для отмены):")
                                continue

                            if cmd == "search_time":
                                user_sessions[user_id] = {"state": "awaiting_search_time", "service_id": payload.get("service_id")}
                                await send_message(client, user_id, "Введите время в формате ЧЧ:ММ (или 'меню' для отмены):")
                                continue

                            if cmd == "search_comment":
                                user_sessions[user_id] = {"state": "awaiting_search_comment", "service_id": payload.get("service_id")}
                                await send_message(client, user_id, "Введите часть комментария (или 'меню' для отмены):")
                                continue

                            if cmd == "back_to_search_menu":
                                service_id = payload.get("service_id")
                                services = await get_active_services(db)
                                await show_search_menu(client, user_id, service_id, services_count=len(services))
                                continue

                            # --- Навигация с учётом фильтров ---
                            service_id = payload.get("service_id")
                            search_time = payload.get("search_time")
                            search_comment = payload.get("search_comment")

                            if cmd == "dates_block":
                                start_date = payload["start_date"]
                                end_date = payload["end_date"]
                                await show_dates_in_block(client, user_id, db, start_date, end_date, service_id, search_time, search_comment)
                            elif cmd == "back_to_dates_blocks":
                                await show_free_dates(client, user_id, db, service_id, search_time, search_comment, search_mode=True)
                            elif cmd == "date":
                                date = payload["date"]
                                await show_time_blocks_for_date(client, user_id, db, date, service_id, search_time, search_comment)
                            elif cmd == "block":
                                date = payload["date"]
                                start = payload["start"]
                                end = payload["end"]
                                await show_slots_in_block(client, user_id, db, date, start, end, service_id, search_time, search_comment)
                            elif cmd == "back_to_blocks":
                                date = payload["date"]
                                await show_time_blocks_for_date(client, user_id, db, date, service_id, search_time, search_comment)
                            elif cmd == "back_to_dates":
                                await show_free_dates(client, user_id, db, service_id, search_time, search_comment, search_mode=True)
                            elif cmd == "book":
                                slot_id = payload["slot_id"]
                                success, data = await book_slot(client, user_id, db, slot_id, service_id)
                                if not success:
                                    await send_message(client, user_id, "❌ Этот слот уже заняли. Выберите другой.")
                                else:
                                    date, time, comment, sid = data
                                    sname = await get_service_name_by_id(db, sid)
                                    service_msg = f"Услуга: {sname}" if sname else ""
                                    await send_message(client, user_id,
                                        f"🎉 Вы успешно записались!\n📅 Дата: {date}\n⏱ Время: {time}\n{service_msg}\n📝 Комментарий: {comment if comment else '—'}")
                                await show_main_menu(client, user_id, is_admin, is_owner)
                            elif cmd == "cancel":
                                slot_id = payload["slot_id"]
                                await cancel_booking(client, user_id, db, slot_id)
                                await show_my_bookings(client, user_id, db)
                            elif cmd == "cmd_show_free":
                                await show_free_dates(client, user_id, db)
                            elif cmd == "cmd_my_bookings":
                                await show_my_bookings(client, user_id, db)
                            elif cmd == "cmd_refresh_menu":
                                await show_main_menu(client, user_id, is_admin, is_owner)
                            elif cmd == "main_menu":
                                await show_main_menu(client, user_id, is_admin, is_owner)
                            elif cmd == "cmd_add_slot":
                                await send_message(client, user_id,
                                    "Отправьте параметры нового слота одним сообщением в формате:\n\n"
                                    "слот [УСЛУГА] [ГГГГ-ММ-ДД] [ЧЧ:ММ] [комментарий]\n"
                                    "Пример: слот Стрижка 2026-08-15 14:00 Комментарий\n\n"
                                    "Если услуга одна, можно опустить её название.\n"
                                    "Или /rasp для нескольких слотов сразу.")
                            elif cmd == "cmd_all_bookings":
                                async with db.execute(
                                    "SELECT s.date, s.time, s.comment, s.client_id, s.service_id, cl.first_name, cl.last_name "
                                    "FROM schedule s LEFT JOIN clients cl ON s.client_id = cl.user_id "
                                    "WHERE s.client_id IS NOT NULL AND s.date >= DATE('now') "
                                    "ORDER BY s.date, s.time"
                                ) as cursor:
                                    rows = await cursor.fetchall()
                                if not rows:
                                    await send_message(client, user_id, "Пока никто не записался (на сегодня и далее).")
                                else:
                                    res = "📋 Действующие записи:\n"
                                    for r in rows:
                                        date, time, comment, cid, sid, fname, lname = r
                                        name = f"{fname} {lname}" if fname else f"id{cid}"
                                        sname = await get_service_name_by_id(db, sid)
                                        service_str = f" ({sname})" if sname else ""
                                        res += f"• {date} в {time} — {name}{service_str}"
                                        if comment:
                                            res += f" | {comment}"
                                        res += "\n"
                                    await send_message(client, user_id, res)
                            continue

                        # ----- Текстовые сообщения -----
                        if event.get("type") != "message_new":
                            continue

                        msg = event["object"]["message"]
                        peer_id = msg["peer_id"]
                        text = msg.get("text", "").strip()

                        async with db.execute("SELECT role FROM admins WHERE user_id = ?", (peer_id,)) as cursor:
                            row = await cursor.fetchone()
                        is_admin = row is not None
                        is_owner = is_admin and (row[0] == 'owner')

                        # Проверка сессии ожидания ввода
                        session = user_sessions.get(peer_id)
                        if session:
                            state = session.get("state")
                            service_id = session.get("service_id")
                            if state in ("awaiting_search_date", "awaiting_search_time", "awaiting_search_comment"):
                                # Разрешаем выход по командам "меню", "назад", "отмена"
                                if text.lower() in ("меню", "назад", "отмена"):
                                    user_sessions.pop(peer_id, None)
                                    await show_main_menu(client, peer_id, is_admin, is_owner)
                                    continue
                            if state == "awaiting_search_date":
                                if is_valid_date(text):
                                    date = fix_date(text)
                                    await show_time_blocks_for_date(client, peer_id, db, date, service_id)
                                    user_sessions.pop(peer_id, None)
                                else:
                                    await send_message(client, peer_id, "❌ Неверный формат даты. Введите ГГГГ-ММ-ДД (или 'меню'):")
                                continue
                            elif state == "awaiting_search_time":
                                if is_valid_time(text):
                                    time = fix_time(text)
                                    await show_free_dates(client, peer_id, db, service_id, time_filter=time, search_mode=True)
                                    user_sessions.pop(peer_id, None)
                                else:
                                    await send_message(client, peer_id, "❌ Неверный формат времени. Введите ЧЧ:ММ (или 'меню'):")
                                continue
                            elif state == "awaiting_search_comment":
                                comment_sub = text.strip()
                                if not comment_sub:
                                    await send_message(client, peer_id, "Введите непустую подстроку (или 'меню'):")
                                    continue
                                await show_free_dates(client, peer_id, db, service_id, comment_filter=comment_sub, search_mode=True)
                                user_sessions.pop(peer_id, None)
                                continue

                        # Аутентификация
                        if text.startswith("/admin"):
                            parts = text.split()
                            if len(parts) > 1:
                                pwd = parts[1]
                                if pwd == OWNER_PASSWORD:
                                    await db.execute("INSERT OR REPLACE INTO admins (user_id, role) VALUES (?, 'owner')", (peer_id,))
                                    await db.commit()
                                    await send_message(client, peer_id, "🔐 Вы стали владельцем бота. Напишите 'меню'.")
                                elif pwd == ADMIN_PASSWORD:
                                    await db.execute("INSERT OR REPLACE INTO admins (user_id, role) VALUES (?, 'admin')", (peer_id,))
                                    await db.commit()
                                    await send_message(client, peer_id, "⚙ Вы стали администратором. Напишите 'меню'.")
                            continue

                        if text.startswith("/unadmin"):
                            await db.execute("DELETE FROM admins WHERE user_id = ?", (peer_id,))
                            await db.commit()
                            await send_message(client, peer_id, "Вы вышли из режима администратора/владельца.")
                            continue

                        if is_owner:
                            if text.startswith("/setadmin"):
                                parts = text.split()
                                if len(parts) == 2:
                                    try:
                                        uid = int(parts[1])
                                        await db.execute("INSERT OR REPLACE INTO admins (user_id, role) VALUES (?, 'admin')", (uid,))
                                        await db.commit()
                                        await send_message(client, peer_id, f"✅ Пользователь {uid} назначен администратором.")
                                    except ValueError:
                                        await send_message(client, peer_id, "Некорректный user_id.")
                                continue
                            if text.startswith("/unsetadmin"):
                                parts = text.split()
                                if len(parts) == 2:
                                    try:
                                        uid = int(parts[1])
                                        await db.execute("DELETE FROM admins WHERE user_id = ? AND role != 'owner'", (uid,))
                                        await db.commit()
                                        await send_message(client, peer_id, f"✅ Администратор {uid} разжалован.")
                                    except ValueError:
                                        await send_message(client, peer_id, "Некорректный user_id.")
                                continue

                        # Главное меню по тексту
                        if text.lower() in ["привет", "начать", "меню", "назад"]:
                            await show_main_menu(client, peer_id, is_admin, is_owner)
                            continue

                        if text in ["📅 Записаться", "🗓 Посмотреть свободные"]:
                            if text == "🗓 Посмотреть свободные":
                                await show_free_dates(client, peer_id, db)
                            else:
                                services = await get_active_services(db)
                                if not services:
                                    await send_message(client, peer_id, "К сожалению, сейчас нет доступных услуг.")
                                    await show_main_menu(client, peer_id, is_admin, is_owner)
                                    continue
                                elif len(services) == 1:
                                    service_id = services[0]["id"]
                                    if not await service_has_free_slots(db, service_id):
                                        await send_message(client, peer_id, "Для этой услуги нет свободных слотов.")
                                        await show_main_menu(client, peer_id, is_admin, is_owner)
                                    else:
                                        user_sessions[peer_id] = {"service_id": service_id}
                                        await show_search_menu(client, peer_id, service_id, services_count=1)
                                else:
                                    actions = [{"label": s["name"], "payload": {"command": "select_service", "service_id": s["id"]}} for s in services]
                                    actions.append({"label": "🔙 Главное меню", "payload": {"command": "main_menu"}})
                                    await send_message(client, peer_id, "Выберите услугу:", keyboard=make_kb_from_actions(actions))
                            continue

                        if text == "🗂 Мои записи":
                            await show_my_bookings(client, peer_id, db)
                            continue

                        # Админские команды (оставлены без изменений)
                        if is_admin:
                            if text.startswith("/addservice"):
                                parts = text.split(maxsplit=1)
                                if len(parts) < 2:
                                    await send_message(client, peer_id, "Использование: /addservice Название услуги")
                                    continue
                                name = parts[1].strip()
                                existing = await get_service_by_name(db, name)
                                if existing:
                                    await send_message(client, peer_id, "❌ Услуга с таким названием уже существует.")
                                else:
                                    await db.execute("INSERT INTO services (name, active) VALUES (?, 1)", (name,))
                                    await db.commit()
                                    await send_message(client, peer_id, f"✅ Услуга '{name}' добавлена.")
                                continue
                            if text.startswith("/delservice"):
                                parts = text.split()
                                if len(parts) < 2:
                                    await send_message(client, peer_id, "Использование: /delservice ID")
                                    continue
                                try:
                                    service_id = int(parts[1])
                                    await db.execute("UPDATE services SET active = 0 WHERE id = ?", (service_id,))
                                    await db.commit()
                                    await send_message(client, peer_id, f"✅ Услуга деактивирована.")
                                except ValueError:
                                    await send_message(client, peer_id, "ID услуги должен быть числом.")
                                continue
                            if text.startswith("/services") or text == "🛠 Услуги":
                                await show_manage_services(client, peer_id, db)
                                continue
                            if text == "➕ Добавить слот":
                                await send_message(client, peer_id,
                                    "Отправьте параметры нового слота одним сообщением в формате:\n\n"
                                    "слот [УСЛУГА] [ГГГГ-ММ-ДД] [ЧЧ:ММ] [комментарий]\n"
                                    "Пример: слот Стрижка 2026-08-15 14:00 Комментарий\n\n"
                                    "Если услуга одна, можно опустить её название.\n"
                                    "Или /rasp для нескольких слотов сразу.")
                                continue
                            if text == "📋 Список всех записей":
                                async with db.execute(
                                    "SELECT s.date, s.time, s.comment, s.client_id, s.service_id, cl.first_name, cl.last_name "
                                    "FROM schedule s LEFT JOIN clients cl ON s.client_id = cl.user_id "
                                    "WHERE s.client_id IS NOT NULL AND s.date >= DATE('now') "
                                    "ORDER BY s.date, s.time"
                                ) as cursor:
                                    rows = await cursor.fetchall()
                                if not rows:
                                    await send_message(client, peer_id, "Пока никто не записался (на сегодня и далее).")
                                else:
                                    res = "📋 Действующие записи:\n"
                                    for r in rows:
                                        date, time, comment, cid, sid, fname, lname = r
                                        name = f"{fname} {lname}" if fname else f"id{cid}"
                                        sname = await get_service_name_by_id(db, sid)
                                        service_str = f" ({sname})" if sname else ""
                                        res += f"• {date} в {time} — {name}{service_str}"
                                        if comment:
                                            res += f" | {comment}"
                                        res += "\n"
                                    await send_message(client, peer_id, res)
                                continue
                            if text.startswith("/rasp"):
                                slots = parse_slots_from_text(text)
                                if not slots:
                                    await send_message(client, peer_id,
                                        "Использование:\n/rasp\nслот [УСЛУГА] ГГГГ-ММ-ДД ЧЧ:ММ комментарий\n...")
                                    continue
                                added = 0
                                for slot in slots:
                                    date, time, comment, service_name = slot["date"], slot["time"], slot["comment"], slot["service_name"]
                                    service_id = None
                                    if service_name:
                                        service_id = await get_service_by_name(db, service_name)
                                        if service_id is None:
                                            continue
                                    else:
                                        services = await get_active_services(db)
                                        if len(services) == 1:
                                            service_id = services[0]["id"]
                                        elif len(services) > 1:
                                            continue
                                    await db.execute(
                                        "INSERT INTO schedule (date, time, comment, service_id) VALUES (?, ?, ?, ?)",
                                        (date, time, comment, service_id)
                                    )
                                    added += 1
                                await db.commit()
                                await send_message(client, peer_id, f"✅ Добавлено слотов: {added}")
                                continue
                            if text.startswith("/del"):
                                lines = text.splitlines()
                                first = lines[0].strip()
                                args = first.split()
                                if len(args) == 1:
                                    slots = parse_slots_from_text(text, with_comment=False)
                                    if not slots:
                                        await send_message(client, peer_id,
                                            "Укажите дату и время, либо дату для удаления всех слотов.\n"
                                            "Примеры:\n/del 2026-08-03 11:00\n/del 2026-08-03\n"
                                            "Или:\n/del\nслот 2026-08-03 11:00\nслот 2026-08-03 12:00")
                                        continue
                                    deleted = 0
                                    for slot in slots:
                                        cur = await db.execute(
                                            "DELETE FROM schedule WHERE date=? AND time=? AND id IN (SELECT id FROM schedule WHERE date=? AND time=? LIMIT 1)",
                                            (slot["date"], slot["time"], slot["date"], slot["time"])
                                        )
                                        deleted += cur.rowcount
                                    await db.commit()
                                    await send_message(client, peer_id, f"🗑 Удалено слотов: {deleted}")
                                elif len(args) == 2:
                                    if is_valid_date(args[1]):
                                        date = args[1]
                                        cur = await db.execute("DELETE FROM schedule WHERE date=?", (date,))
                                        await db.commit()
                                        await send_message(client, peer_id, f"🗑 Удалены все слоты на {date} (затронуто: {cur.rowcount}).")
                                    else:
                                        await send_message(client, peer_id, "Неверный формат даты.")
                                elif len(args) >= 3:
                                    date, time = args[1], args[2]
                                    if not (is_valid_date(date) and is_valid_time(time)):
                                        await send_message(client, peer_id, "Неверный формат даты/времени.")
                                        continue
                                    cur = await db.execute(
                                        "DELETE FROM schedule WHERE id = (SELECT id FROM schedule WHERE date=? AND time=? LIMIT 1)",
                                        (date, time)
                                    )
                                    await db.commit()
                                    if cur.rowcount:
                                        await send_message(client, peer_id, f"✅ Слот {date} {time} удалён.")
                                    else:
                                        await send_message(client, peer_id, "❌ Такого слота не найдено.")
                                else:
                                    await send_message(client, peer_id, "Неверный формат.")
                                continue
                            if text.startswith("/free"):
                                lines = text.splitlines()
                                first = lines[0].strip()
                                args = first.split()
                                if len(args) == 1:
                                    slots = parse_slots_from_text(text, with_comment=False)
                                    if not slots:
                                        await send_message(client, peer_id,
                                            "Укажите дату и время, или дату для освобождения всех занятых слотов.\n"
                                            "Примеры:\n/free 2026-08-03 11:00\n/free 2026-08-03\n"
                                            "Или:\n/free\nслот 2026-08-03 11:00\nслот 2026-08-03 12:00")
                                        continue
                                    freed = 0
                                    for slot in slots:
                                        cur = await db.execute(
                                            "UPDATE schedule SET client_id = NULL WHERE date=? AND time=? AND client_id IS NOT NULL AND id IN (SELECT id FROM schedule WHERE date=? AND time=? AND client_id IS NOT NULL LIMIT 1)",
                                            (slot["date"], slot["time"], slot["date"], slot["time"])
                                        )
                                        freed += cur.rowcount
                                    await db.commit()
                                    await send_message(client, peer_id, f"🔓 Отменено записей: {freed}")
                                elif len(args) == 2:
                                    if is_valid_date(args[1]):
                                        date = args[1]
                                        cur = await db.execute(
                                            "UPDATE schedule SET client_id = NULL WHERE date=? AND client_id IS NOT NULL",
                                            (date,)
                                        )
                                        await db.commit()
                                        await send_message(client, peer_id, f"🔓 Все записи на {date} отменены (затронуто: {cur.rowcount}).")
                                    else:
                                        await send_message(client, peer_id, "Неверный формат даты.")
                                elif len(args) >= 3:
                                    date, time = args[1], args[2]
                                    if not (is_valid_date(date) and is_valid_time(time)):
                                        await send_message(client, peer_id, "Неверный формат даты/времени.")
                                        continue
                                    cur = await db.execute(
                                        "UPDATE schedule SET client_id = NULL WHERE id = (SELECT id FROM schedule WHERE date=? AND time=? AND client_id IS NOT NULL LIMIT 1)",
                                        (date, time)
                                    )
                                    await db.commit()
                                    if cur.rowcount:
                                        await send_message(client, peer_id, f"✅ Бронь на {date} {time} снята.")
                                    else:
                                        await send_message(client, peer_id, "❌ Этот слот не был занят или не существует.")
                                else:
                                    await send_message(client, peer_id, "Неверный формат.")
                                continue
                            if text.startswith("/exec"):
                                if not is_admin:
                                    await send_message(client, peer_id, "⛔ Недостаточно прав.")
                                    continue
                                sql = text[5:].strip()
                                if not sql:
                                    await send_message(client, peer_id, "❌ Укажите SQL-запрос после /exec")
                                    continue
                                try:
                                    cursor = await db.execute(sql)
                                    upper_sql = sql.strip().upper()
                                    if any(upper_sql.startswith(kw) for kw in ("SELECT", "PRAGMA", "EXPLAIN", "WITH")):
                                        rows = await cursor.fetchall()
                                        if not rows:
                                            result = "✅ Запрос выполнен. Нет данных."
                                        else:
                                            limited = rows[:30]
                                            lines = [" | ".join(str(item) if item is not None else "NULL" for item in row) for row in limited]
                                            result = "\n".join(lines)
                                            if len(rows) > 30:
                                                result += f"\n... и ещё {len(rows)-30} строк."
                                    else:
                                        await db.commit()
                                        affected = cursor.rowcount
                                        result = f"✅ Запрос выполнен. Затронуто строк: {affected}"
                                except Exception as e:
                                    result = f"❌ Ошибка SQL: {e}"
                                if len(result) > 4000:
                                    result = result[:3990] + "\n... [обрезано]"
                                await send_message(client, peer_id, f"```\n{result}\n```")
                                continue
                            if text.lower().startswith("слот "):
                                content = text[5:].strip()
                                parts = content.split()
                                if len(parts) < 3:
                                    await send_message(client, peer_id, "❌ Недостаточно параметров. Формат: слот [УСЛУГА] ДАТА ВРЕМЯ КОММЕНТАРИЙ")
                                    continue
                                date_pattern = re.compile(r'^\d{4}-\d{2}-\d{2}$')
                                if date_pattern.match(parts[0]):
                                    date = fix_date(parts[0])
                                    time = fix_time(parts[1])
                                    comment = " ".join(parts[2:]) if len(parts) > 2 else ""
                                    service_name = None
                                else:
                                    if len(parts) < 4:
                                        await send_message(client, peer_id, "❌ Недостаточно параметров.")
                                        continue
                                    service_name = parts[0]
                                    date = fix_date(parts[1])
                                    time = fix_time(parts[2])
                                    comment = " ".join(parts[3:]) if len(parts) > 3 else ""
                                if not (is_valid_date(date) and is_valid_time(time)):
                                    await send_message(client, peer_id, "❌ Неверный формат даты или времени.")
                                    continue
                                service_id = None
                                if service_name:
                                    service_id = await get_service_by_name(db, service_name)
                                    if service_id is None:
                                        await send_message(client, peer_id, f"❌ Услуга '{service_name}' не найдена.")
                                        continue
                                else:
                                    services = await get_active_services(db)
                                    if len(services) == 1:
                                        service_id = services[0]["id"]
                                    elif len(services) > 1:
                                        await send_message(client, peer_id, "❌ Укажите услугу, так как их несколько.")
                                        continue
                                await db.execute(
                                    "INSERT INTO schedule (date, time, comment, service_id) VALUES (?, ?, ?, ?)",
                                    (date, time, comment, service_id)
                                )
                                await db.commit()
                                await send_message(client, peer_id, "✅ Слот успешно добавлен.")
                                continue

                        # Неизвестная команда
                        await send_message(client, peer_id, "Я не понял команду. Напишите 'меню' для навигации.")
                        await show_main_menu(client, peer_id, is_admin, is_owner)
                except Exception as e:
                    logger.exception("Непредвиденная ошибка в цикле: %s", e)
                    await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())