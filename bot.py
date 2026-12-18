"""
BASSA — бот заявок бригадирів (@BASSA_supplybot), версія 2.

Бригадир подає заявку (Склад / Підряд / Дати / Компенсація) →
відповідальний МТЗ отримує картку в особистий чат з кнопками →
опис виконаного (+ сума, + файл) → заявка одразу у гілці «Виконані» →
бригадир підтверджує або повертає.

Склад: Міла (видача), скло/дзеркало — Євген. Якщо матеріалу немає — Міла
передає на закупівлю Юлі, після закупівлі заявка повертається Мілі на видачу.
"""
import logging
import os
import re
import json
import asyncio
from datetime import datetime, timedelta, date
import pytz
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton, BotCommand,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, ConversationHandler,
)
import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ============ КОНФІГ ============
BOT_TOKEN        = os.environ["BOT_TOKEN"]
GROUP_CHAT_ID    = int(os.environ["GROUP_CHAT_ID"])
GROUP_TOPIC_ID   = int(os.environ["GROUP_TOPIC_ID"])                      # «Активні»
GROUP_TOPIC_DONE = int(os.environ.get("GROUP_TOPIC_DONE", "12262"))      # «Виконані»
SHEET_ID         = os.environ["SHEET_ID"]
GOOGLE_CREDS     = os.environ["GOOGLE_CREDS"]

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "vbm02")
ADMIN_NAME     = os.environ.get("ADMIN_NAME", "Роман (МТЗ)")

MILA   = "latomka"
YULIA  = "Yuliia_lohanets"
YEVHEN = "Ievgenanosov"
DENYS  = "B_DH_1"
STAFF_NAMES = {MILA: "Міла", YULIA: "Юля", YEVHEN: "Євген", DENYS: "Денис"}
STAFF_USERNAMES = [MILA, YULIA, YEVHEN, DENYS] + [
    u.strip().lstrip("@") for u in os.environ.get("EXTRA_STAFF", "").split(",") if u.strip()]

ADMIN_CHAT_ID = None
STAFF_CHAT_IDS = {}          # username -> chat_id (заповнюється після /start)

KYIV_TZ    = pytz.timezone("Europe/Kiev")
WORK_START = 9
WORK_END   = 18
WORK_DAYS  = [0, 1, 2, 3, 4]

SOURCE = "Бригадири"
AUTO_CLOSE_WORK_MIN = int(os.environ.get("AUTO_CLOSE_WORK_HOURS", "24")) * 60
DIGEST_HOUR  = 8     # щоденний дайджест, пн–пт
REPORT_HOUR  = 9     # тижневий звіт, понеділок

# ============ СТРУКТУРА ЗАЯВОК ============
DEPTS = {
    "Склад":       {"btn": "🏭 Склад — отримати матеріали",  "sla": 240},
    "Підряд":      {"btn": "🔨 Підряд — передати в роботу",  "sla": 20},
    "Дати":        {"btn": "📅 Дати — уточнити терміни",     "sla": 20},
    "Компенсація": {"btn": "💰 Компенсація — відшкодування", "sla": 240},
}
DEPT_ORDER = ["Склад", "Підряд", "Дати", "Компенсація"]

SUBTYPES = {
    "Склад": [
        ("🔩 Фурнітура",        MILA),
        ("🔧 Метизи",           MILA),
        ("🪟 Скло / Дзеркало",  YEVHEN),
        ("📏 Кромка / Профіль", MILA),
        ("🏗 Метал",            MILA),
    ],
    "Підряд": [
        ("🧴 Шкіра / Тканина",      YEVHEN),
        ("🎨 Порошкове фарбування", YEVHEN),
        ("🪵 Шпонування",           YEVHEN),
        ("🪨 Камінь",               DENYS),
        ("🗜 Прес / Склеювання",    YEVHEN),
        ("🔩 Метал (обробка)",      YEVHEN),
        ("🌲 Дерево / Масив",       YEVHEN),
    ],
    "Дати": [
        ("📦 Матеріал",       YULIA),
        ("🛠 Послуги/Підряд", YEVHEN),
    ],
    "Компенсація": [],
}
COMP_EXECUTOR     = DENYS
PURCHASE_EXECUTOR = YULIA       # кому Міла передає «немає на складі — закупити»

# Де при закритті питати суму
AMOUNT_DEPTS = {"Підряд", "Компенсація"}

CLOSE_HINT = {
    "Склад":       "Вкажіть № видаткової накладної / ордеру і що видано",
    "Підряд":      "Що зроблено: підрядник, дата орієнтовної готовності, № замовлення/рахунку",
    "Дати":        "Вкажіть актуальну дату і коментар",
    "Компенсація": "Підтвердження: коли і як виплачено, коментар",
    "purchase":    "Що закуплено, № накладної, коли прийшло на склад",
}

# ============ СТАТУСИ ============
ST_NEW      = "Нова"
ST_WORK     = "В роботі"
ST_PURCHASE = "Закупівля"
ST_BACK     = "Повернено"
ST_WAIT     = "Очікує підтвердження"
ST_DONE     = "Виконано"
ST_AUTO     = "Виконано (авто)"
OPEN_STATUSES   = {s.lower() for s in (ST_NEW, ST_WORK, ST_PURCHASE, ST_BACK)}
CLOSED_STATUSES = {s.lower() for s in (ST_WAIT, ST_DONE, ST_AUTO)}

# ============ ТАБЛИЦЯ ============
SHEET_HEADERS = [
    # старі колонки (порядок збережено)
    "request_id", "created_at", "department", "sub_type", "priority",
    "order_num", "product", "details", "deadline",
    "status", "manager_comment", "updated_at",
    "chat_id_master", "message_id_group", "logist_tag",
    "deadline_response", "responded_at", "response_time_min", "is_overdue",
    "reminder_count", "logist_reaction_min",
    "master_name", "master_username",
    # нові колонки
    "logist_name", "logist_username", "done_msg_id", "done_text",
    "source", "comp_amount", "amount", "taken_at", "confirmed_at", "return_count",
    "file_id", "file_is_doc", "answer_file_id", "answer_file_is_doc",
    "mgr_msg_id", "staff_msgs", "group_is_media", "purchase_note",
    "ask_from", "chat_log", "v2",
]

# ============ ЧАС ============
def now_kyiv() -> datetime:
    return datetime.now(KYIV_TZ).replace(tzinfo=None)

def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M")

def parse_dt(s) -> datetime:
    try:
        return datetime.strptime(str(s).strip(), "%d.%m.%Y %H:%M")
    except Exception:
        return None

def is_work_time() -> bool:
    n = now_kyiv()
    return n.weekday() in WORK_DAYS and WORK_START <= n.hour < WORK_END

def add_work_minutes(dt: datetime, minutes: int) -> datetime:
    def next_work_start(d):
        d = d.replace(second=0, microsecond=0)
        if d.weekday() not in WORK_DAYS or d.hour >= WORK_END:
            d = d.replace(hour=WORK_START, minute=0) + timedelta(days=1)
            while d.weekday() not in WORK_DAYS:
                d += timedelta(days=1)
        elif d.hour < WORK_START:
            d = d.replace(hour=WORK_START, minute=0)
        return d
    remaining, current = minutes, next_work_start(dt)
    while remaining > 0:
        end_of_day = current.replace(hour=WORK_END, minute=0)
        left = int((end_of_day - current).total_seconds() / 60)
        if remaining <= left:
            current += timedelta(minutes=remaining)
            remaining = 0
        else:
            remaining -= left
            current = current.replace(hour=WORK_START, minute=0) + timedelta(days=1)
            while current.weekday() not in WORK_DAYS:
                current += timedelta(days=1)
    return current

def calc_work_minutes(start: datetime, end: datetime) -> int:
    if not start or not end or end <= start:
        return 0
    total, cur = 0, start.replace(second=0, microsecond=0)
    while cur < end:
        if cur.weekday() not in WORK_DAYS or cur.hour >= WORK_END:
            cur = cur.replace(hour=WORK_START, minute=0) + timedelta(days=1)
            continue
        if cur.hour < WORK_START:
            cur = cur.replace(hour=WORK_START, minute=0)
            continue
        day_end = min(cur.replace(hour=WORK_END, minute=0), end)
        total += max(0, int((day_end - cur).total_seconds() / 60))
        cur = cur.replace(hour=WORK_START, minute=0) + timedelta(days=1)
    return total

def format_work_time(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} хв"
    h, m = divmod(minutes, 60)
    return f"{h} год" + (f" {m} хв" if m else "")

def parse_deadline(text: str):
    """'05.01', '5.1.27', '05.01.2027', 'сьогодні', 'завтра' -> 'dd.mm.yyyy' або None"""
    t = text.strip().lower().replace("/", ".").replace(",", ".").replace("-", ".")
    today = now_kyiv().date()
    if t in ("сьогодні", "сегодня"):
        return today.strftime("%d.%m.%Y")
    if t in ("завтра",):
        return (today + timedelta(days=1)).strftime("%d.%m.%Y")
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?", t)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    year = today.year if not y else (2000 + int(y) if len(y) == 2 else int(y))
    try:
        dl = date(year, mo, d)
    except ValueError:
        return None
    if not y and dl < today:            # «05.01» у грудні — це наступний рік
        dl = date(year + 1, mo, d)
    if dl < today:
        return None
    return dl.strftime("%d.%m.%Y")

# ============ СУМИ ============
def parse_amount(text: str):
    t = str(text).lower().replace("грн", "").replace("uah", "").replace("₴", "")
    t = t.replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        v = float(t)
        return v if v >= 0 else None
    except ValueError:
        return None

def amount_str(v) -> str:
    if v is None:
        return ""
    return str(int(v)) if float(v).is_integer() else f"{v:.2f}"

def fmt_amount(raw) -> str:
    if raw is None or str(raw).strip() == "":
        return ""
    v = parse_amount(raw)
    if v is None:
        return str(raw)
    if v == 0:
        return "без витрат"
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + " грн"

# ============ GOOGLE SHEETS ============
_gc = None

def _client():
    global _gc
    if _gc is None:
        raw = GOOGLE_CREDS.strip()
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            info = json.loads(re.sub(r'\n(?![^"]*")', '', raw))
        creds = Credentials.from_service_account_info(info, scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive"])
        _gc = gspread.authorize(creds)
    return _gc

def get_book():
    return _client().open_by_key(SHEET_ID)

def get_sheet():
    return get_book().sheet1

def get_ws(name: str, header: list):
    book = get_book()
    try:
        return book.worksheet(name)
    except Exception:
        ws = book.add_worksheet(title=name, rows=100, cols=max(3, len(header)))
        ws.append_row(header)
        return ws

def ensure_headers():
    try:
        ws = get_sheet()
        headers = ws.row_values(1)
        if not headers:
            ws.append_row(SHEET_HEADERS)
            return
        missing = [h for h in SHEET_HEADERS if h not in headers]
        if not missing:
            return
        need = len(headers) + len(missing)
        if ws.col_count < need:
            ws.add_cols(need - ws.col_count)
        ws.batch_update([{"range": rowcol_to_a1(1, len(headers) + 1 + i), "values": [[h]]}
                         for i, h in enumerate(missing)])
        logger.info(f"ensure_headers: додано {missing}")
        global HEADERS
        HEADERS = []
    except Exception as e:
        logger.error(f"ensure_headers: {e}")

HEADERS = []

def _retry(fn, *a, **kw):
    """Повтор при перевищенні ліміту запитів Google (429)"""
    import time
    for attempt in range(4):
        try:
            return fn(*a, **kw)
        except gspread.exceptions.APIError as e:
            if "429" in str(e) and attempt < 3:
                time.sleep(15 * (attempt + 1))
                continue
            raise

def headers() -> list:
    global HEADERS
    if not HEADERS:
        HEADERS = _retry(get_sheet().row_values, 1)
    return HEADERS

def all_records() -> list:
    try:
        return _retry(get_sheet().get_all_records)
    except Exception as e:
        logger.error(f"all_records: {e}")
        return []

def get_row(rid: str) -> dict:
    for r in all_records():
        if str(r.get("request_id", "")).strip() == str(rid).strip():
            return r
    return {}

def _find_row_num(ws, rid: str):
    try:
        cell = _retry(ws.find, str(rid), in_column=1)
    except Exception:
        cell = None
    return cell.row if cell else None

def update_fields(rid: str, fields: dict) -> bool:
    """Одним запитом оновлює кілька полів заявки"""
    try:
        ws = get_sheet()
        h  = headers()
        i  = _find_row_num(ws, rid)
        if not i:
            logger.error(f"update_fields: {rid} не знайдено")
            return False
        data = [{"range": rowcol_to_a1(i, h.index(k) + 1), "values": [[str(v)]]}
                for k, v in fields.items() if k in h]
        if data:
            _retry(ws.batch_update, data)
        return True
    except Exception as e:
        logger.error(f"update_fields {rid}: {e}")
    return False

def append_request(row: dict):
    try:
        ws = get_sheet()
        h = headers() or SHEET_HEADERS
        _retry(ws.append_row, [str(row.get(k, "")) for k in h])
    except Exception as e:
        logger.error(f"append_request: {e}")

def next_id() -> str:
    """Лічильник у аркуші Counter (B1) — сумісно зі старою версією"""
    try:
        ws = get_ws("Counter", ["last_id"])
        val = ws.acell("B1").value
        n = int(val) + 1 if val and str(val).isdigit() else 1
        ws.update(range_name="B1", values=[[n]])
        return f"REQ-{n:04d}"
    except Exception as e:
        logger.error(f"next_id: {e}")
        return f"REQ-{int(now_kyiv().timestamp()) % 100000:05d}"

def save_chat_id(role: str, chat_id: int):
    try:
        ws = get_ws("ChatIDs", ["role", "chat_id", "updated_at"])
        for i, r in enumerate(ws.get_all_records(), start=2):
            if r.get("role") == role:
                ws.batch_update([{"range": f"B{i}:C{i}", "values": [[str(chat_id), fmt_dt(now_kyiv())]]}])
                return
        ws.append_row([role, str(chat_id), fmt_dt(now_kyiv())])
    except Exception as e:
        logger.error(f"save_chat_id: {e}")

def load_chat_ids():
    global ADMIN_CHAT_ID
    try:
        ws = get_ws("ChatIDs", ["role", "chat_id", "updated_at"])
        for r in ws.get_all_records():
            role, cid = str(r.get("role", "")), str(r.get("chat_id", "")).strip()
            if not cid.lstrip("-").isdigit():
                continue
            if role == "ADMIN":
                ADMIN_CHAT_ID = int(cid)
            elif role == "MILA":                      # стара роль
                STAFF_CHAT_IDS.setdefault(MILA, int(cid))
            elif role.startswith("STAFF_"):
                STAFF_CHAT_IDS[role[6:]] = int(cid)
        logger.info(f"chat ids: ADMIN={ADMIN_CHAT_ID} STAFF={STAFF_CHAT_IDS}")
    except Exception as e:
        logger.error(f"load_chat_ids: {e}")

def meta_get(key: str) -> str:
    try:
        for r in get_ws("Meta", ["key", "value"]).get_all_records():
            if r.get("key") == key:
                return str(r.get("value", ""))
    except Exception as e:
        logger.error(f"meta_get: {e}")
    return ""

def meta_set(key: str, value: str):
    try:
        ws = get_ws("Meta", ["key", "value"])
        for i, r in enumerate(ws.get_all_records(), start=2):
            if r.get("key") == key:
                ws.batch_update([{"range": f"B{i}", "values": [[value]]}])
                return
        ws.append_row([key, value])
    except Exception as e:
        logger.error(f"meta_set: {e}")

# ============ ДОПОМІЖНЕ ============
def tag(uname: str) -> str:
    return "@" + uname if uname else ""

def executor_of(r: dict) -> str:
    return str(r.get("logist_tag", "")).strip().lstrip("@").split()[0] if r.get("logist_tag") else ""

def staff_name(uname: str) -> str:
    if uname == ADMIN_USERNAME:
        return ADMIN_NAME
    return STAFF_NAMES.get(uname, tag(uname) or "—")

def is_staff(uname: str) -> bool:
    return uname in STAFF_USERNAMES or uname == ADMIN_USERNAME

def staff_uname_by_chat(cid: int) -> str:
    if ADMIN_CHAT_ID and cid == ADMIN_CHAT_ID:
        return ADMIN_USERNAME
    for u, c in STAFF_CHAT_IDS.items():
        if c == cid:
            return u
    return ""

def pri_icon(r) -> str:
    return "🔴" if "термін" in str(r.get("priority", "")).lower() else "🟢"

def dept_line(r: dict) -> str:
    sub = r.get("sub_type", "")
    return f"{r.get('department', '')}" + (f" → {sub}" if sub else "")

def task_text(r: dict) -> str:
    t  = f"📌 {dept_line(r)}\n"
    t += f"👤 Від: {r.get('master_name', '')}" + (f" (@{r.get('master_username')})" if r.get("master_username") else "") + "\n"
    t += f"🔢 Замовлення: #{r.get('order_num', '')}\n"
    t += f"🪑 Виріб: {r.get('product', '')}\n"
    if r.get("details"):
        t += f"📝 Запит: {r.get('details')}\n"
    if fmt_amount(r.get("comp_amount", "")):
        t += f"💰 Сума до компенсації: {fmt_amount(r.get('comp_amount'))}\n"
    if r.get("deadline"):
        t += f"📅 Дедлайн: {r.get('deadline')}\n"
    return t

def log_text(r: dict) -> str:
    log = str(r.get("chat_log", "")).strip()
    return f"\n💬 Листування:\n{log}\n" if log else ""

def result_text(r: dict) -> str:
    t = ""
    if r.get("manager_comment"):
        t += f"💬 {r.get('manager_comment')}\n"
    if fmt_amount(r.get("amount", "")):
        t += f"💰 Витрачено: {fmt_amount(r.get('amount'))}\n"
    return t

CAPTION_MAX = 1000

async def _safe_delete(bot, chat_id, msg_id):
    if not chat_id or not msg_id:
        return
    try:
        await bot.delete_message(chat_id=int(chat_id), message_id=int(msg_id))
    except Exception:
        pass

async def _send_any(bot, chat_id, text, markup=None, file_id="", is_doc=False, thread=None):
    if file_id and is_doc:
        return await bot.send_document(chat_id=chat_id, document=file_id, caption=text[:CAPTION_MAX],
                                       reply_markup=markup, message_thread_id=thread)
    if file_id:
        return await bot.send_photo(chat_id=chat_id, photo=file_id, caption=text[:CAPTION_MAX],
                                    reply_markup=markup, message_thread_id=thread)
    return await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, message_thread_id=thread)

async def _edit_any(bot, chat_id, msg_id, text, markup=None, is_media=False):
    try:
        if is_media:
            await bot.edit_message_caption(chat_id=chat_id, message_id=int(msg_id),
                                           caption=text[:CAPTION_MAX], reply_markup=markup)
        else:
            await bot.edit_message_text(chat_id=chat_id, message_id=int(msg_id), text=text, reply_markup=markup)
        return True
    except Exception as e:
        if "not modified" in str(e).lower():
            return True
        logger.error(f"_edit_any {chat_id}/{msg_id}: {e}")
        return False

def ikb(rows):
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])

# ============ МЕНЮ ============
BTN_NEW    = "📝 Нова заявка"
BTN_MY     = "🔄 Мої заявки"
BTN_CLOSED = "✅ Закриті"
BTN_TASKS  = "📋 Мої задачі"
BTN_ALL    = "📊 Всі відкриті"
BTN_REPORT = "📈 Звіт за тиждень"
MENU_TEXTS = (BTN_NEW, BTN_MY, BTN_CLOSED, BTN_TASKS, BTN_ALL, BTN_REPORT)
MENU_FILTER = filters.Regex("^(" + "|".join(re.escape(t) for t in MENU_TEXTS) + ")$")
TEXT_IN = filters.TEXT & ~filters.COMMAND & ~MENU_FILTER

def menu_for(uname: str):
    if uname == ADMIN_USERNAME:
        rows = [[BTN_ALL, BTN_TASKS], [BTN_REPORT]]
    elif uname in STAFF_USERNAMES:
        rows = [[BTN_TASKS]]
    else:
        rows = [[BTN_NEW], [BTN_MY, BTN_CLOSED]]
    return ReplyKeyboardMarkup([[KeyboardButton(t) for t in r] for r in rows],
                               resize_keyboard=True, is_persistent=True)

# ---- «екран»: тимчасові повідомлення (новий екран прибирає попередні) ----
async def send_screen(context, chat_id: int, uname: str, text: str, rows=None, ud=None):
    ud = context.user_data if ud is None else ud
    ui = ud.setdefault("ui_msgs", [])
    if rows:
        msg = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=ikb(rows))
        ui.append(msg.message_id)
        return msg
    msg = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=menu_for(uname))
    old = [m for m in ui if m != msg.message_id]
    ud["ui_msgs"] = [msg.message_id]
    for m in old:
        await _safe_delete(context.bot, chat_id, m)
    return msg

async def screen(update: Update, context, text: str, rows=None):
    if update.message:
        await _safe_delete(context.bot, update.effective_chat.id, update.message.message_id)
    return await send_screen(context, update.effective_chat.id, update.effective_user.username or "", text, rows)

async def screen_for(app_or_ctx, chat_id: int, text: str):
    """Екран іншому користувачу (без його update)"""
    from types import SimpleNamespace
    app = getattr(app_or_ctx, "application", app_or_ctx)
    ud  = app.user_data[chat_id]
    ctx = SimpleNamespace(bot=app.bot, user_data=ud)
    try:
        await send_screen(ctx, chat_id, staff_uname_by_chat(chat_id), text, ud=ud)
    except Exception as e:
        logger.error(f"screen_for {chat_id}: {e}")

# ============ КАРТКИ ============
# --- картка бригадира (одна на заявку) ---
def master_card_text(r: dict, status_line: str, extra: str = "") -> str:
    t = f"{status_line}\n\n📋 {r.get('request_id', '')}\n" + task_text(r)
    if r.get("logist_name"):
        t += f"👷 {r.get('logist_name')}\n"
    if extra:
        t += f"\n{extra}"
    return t

async def master_card(bot, r: dict, text: str, rows=None, file_id="", is_doc=False):
    cid = str(r.get("chat_id_master", "")).strip()
    if not cid.lstrip("-").isdigit():
        return
    old = str(r.get("mgr_msg_id") or "")
    try:
        msg = await _send_any(bot, int(cid), text, ikb(rows), file_id, is_doc)
    except Exception as e:
        logger.error(f"master_card: {e}")
        return
    if old and old != str(msg.message_id):
        await _safe_delete(bot, cid, old)
    r["mgr_msg_id"] = str(msg.message_id)
    update_fields(r["request_id"], {"mgr_msg_id": msg.message_id})

async def master_card_delete(bot, r: dict, *extra_ids):
    cid = r.get("chat_id_master")
    for mid in {str(r.get("mgr_msg_id") or ""), *[str(x) for x in extra_ids if x]}:
        await _safe_delete(bot, cid, mid)
    if r.get("mgr_msg_id"):
        r["mgr_msg_id"] = ""
        update_fields(r["request_id"], {"mgr_msg_id": ""})

# --- картки МТЗ (по одній в кожному чаті) ---
def get_staff_msgs(r: dict) -> dict:
    try:
        return {str(k): int(v) for k, v in json.loads(str(r.get("staff_msgs") or "{}")).items()}
    except Exception:
        return {}

def set_staff_msgs(r: dict, m: dict):
    r["staff_msgs"] = json.dumps(m)
    update_fields(r["request_id"], {"staff_msgs": r["staff_msgs"]})

STATUS_TITLE = {
    ST_NEW.lower(): "🆕 Нова заявка", ST_WORK.lower(): "🔄 В роботі",
    ST_PURCHASE.lower(): "📦 Закупівля", ST_BACK.lower(): "↩️ Повернено бригадиром",
}

def staff_card_text(r: dict, prefix: str = "") -> str:
    title = STATUS_TITLE.get(str(r.get("status", "")).lower(), "🆕 Заявка")
    t = (f"⚡️ {prefix}\n\n" if prefix else "")
    t += f"{pri_icon(r)} {title} | {r.get('request_id', '')}\n\n" + task_text(r)
    if r.get("purchase_note"):
        t += f"📦 Закупівля: {r.get('purchase_note')}\n"
    t += log_text(r)
    sla = r.get("deadline_response", "")
    if sla and str(r.get("status", "")).lower() == ST_NEW.lower():
        t += f"\n⏰ Взяти до: {sla}"
    return t

def exec_rows(r: dict, taken: bool) -> list:
    rid = r["request_id"]
    st  = str(r.get("status", "")).lower()
    rows = []
    if st == ST_PURCHASE.lower():
        if not taken:
            rows.append([("▶️ Взяти в роботу", f"take|{rid}")])
        rows.append([("✅ Закуплено — на складі", f"bought|{rid}")])
    else:
        if not taken:
            rows.append([("▶️ Взяти в роботу", f"take|{rid}")])
        rows.append([("✅ Виконано", f"close|{rid}")])
        if executor_of(r) == MILA:
            rows.append([("📦 Немає на складі — на закупку", f"buy|{rid}")])
    rows.append([("❓ Уточнити у бригадира", f"ask|{rid}")])
    return rows

def admin_rows(rid: str) -> list:
    return [[("✍️ Відповісти самому", f"areply|{rid}")]]

async def staff_card(bot, r: dict, chat_id: int, text: str, rows=None):
    """Замінює картку заявки в одному чаті МТЗ/адміна"""
    m = get_staff_msgs(r)
    old = m.get(str(chat_id))
    try:
        msg = await _send_any(bot, chat_id, text, ikb(rows), r.get("file_id", ""), r.get("file_is_doc") == "1")
    except Exception as e:
        logger.error(f"staff_card {chat_id}: {e}")
        return
    if old and old != msg.message_id:
        await _safe_delete(bot, chat_id, old)
    m[str(chat_id)] = msg.message_id
    set_staff_msgs(r, m)

async def staff_cards_delete(bot, r: dict, keep_chat=None):
    m = get_staff_msgs(r)
    if not m:
        return
    left = {}
    for cid, mid in m.items():
        if keep_chat and cid == str(keep_chat):
            left[cid] = mid
            continue
        await _safe_delete(bot, cid, mid)
    set_staff_msgs(r, left)

async def notify_executor(app_or_ctx, r: dict, prefix: str = ""):
    """Надсилає картку виконавцю + адміну (з «Відповісти самому»)"""
    bot = app_or_ctx.bot
    ex  = executor_of(r)
    cid = STAFF_CHAT_IDS.get(ex)
    text = staff_card_text(r, prefix)
    if cid:
        await staff_card(bot, r, cid, text, exec_rows(r, taken=False))
    elif ADMIN_CHAT_ID:
        try:
            await bot.send_message(chat_id=ADMIN_CHAT_ID,
                                   text=f"⚠️ {tag(ex)} ще не натиснув /start у боті — заявку "
                                        f"{r['request_id']} видно тільки в групі.")
        except Exception:
            pass
    if ADMIN_CHAT_ID and ADMIN_CHAT_ID != cid:
        await staff_card(bot, r, ADMIN_CHAT_ID, text + f"\n👷 Відповідальний: {tag(ex)}", admin_rows(r["request_id"]))

# --- картка в групі «Активні» ---
def group_card_text(r: dict, extra: str = "") -> str:
    st = str(r.get("status", "")).lower()
    title = STATUS_TITLE.get(st, "🆕 Нова заявка")
    t  = f"{pri_icon(r)} {title} | {r.get('request_id', '')}\n\n" + task_text(r)
    if r.get("purchase_note"):
        t += f"📦 Закупівля: {r.get('purchase_note')}\n"
    t += log_text(r)
    t += f"\n👷 Відповідальний: {tag(executor_of(r))}"
    if st == ST_WORK.lower() and r.get("logist_name"):
        t += f" (взяв(ла): {r.get('logist_name')})"
    if extra:
        t += f"\n{extra}"
    return t

async def group_card(bot, r: dict, extra: str = "", repost: bool = False):
    """Створює або оновлює повідомлення заявки в гілці «Активні»"""
    text = group_card_text(r, extra)
    mid  = str(r.get("message_id_group") or "")
    media = r.get("group_is_media") == "1"
    if mid and not repost:
        if await _edit_any(bot, GROUP_CHAT_ID, mid, text, is_media=media):
            return
    if mid:
        await _safe_delete(bot, GROUP_CHAT_ID, mid)
    try:
        msg = await _send_any(bot, GROUP_CHAT_ID, text, None, r.get("file_id", ""),
                              r.get("file_is_doc") == "1", thread=GROUP_TOPIC_ID)
        r["message_id_group"] = str(msg.message_id)
        r["group_is_media"]   = "1" if r.get("file_id") else ""
        update_fields(r["request_id"], {"message_id_group": msg.message_id,
                                        "group_is_media": r["group_is_media"]})
    except Exception as e:
        logger.error(f"group_card: {e}")

# --- повідомлення в гілці «Виконані» ---
def done_text(r: dict, state: str) -> str:
    t  = f"✅ ВИКОНАНО | {r.get('request_id', '')}\n"
    if state == "wait":
        t += "⏳ Очікує підтвердження бригадира\n"
    elif state == "auto":
        t += f"🤖 Закрито автоматично {fmt_dt(now_kyiv())} (бригадир не підтвердив)\n"
    elif state == "manual":
        t += f"🗂 Закрито вручну {fmt_dt(now_kyiv())}\n"
    elif state == "cancel":
        t = f"🚫 СКАСОВАНО | {r.get('request_id', '')}\n🗂 {fmt_dt(now_kyiv())}\n"
    else:
        t += f"👍 Підтверджено бригадиром {fmt_dt(now_kyiv())}\n"
    t += "\n" + task_text(r)
    if r.get("purchase_note"):
        t += f"📦 Закупівля: {r.get('purchase_note')}\n"
    t += log_text(r)
    res = result_text(r)
    if res:
        t += f"\n✅ Що зроблено:\n{res}"
    t += f"\n👷 Виконав(ла): {r.get('logist_name', '')}\n"
    mins = calc_work_minutes(parse_dt(r.get("created_at")), parse_dt(r.get("responded_at")) or now_kyiv())
    t += f"⏱ Час виконання: {format_work_time(mins)} (роб.)"
    if str(r.get("return_count", "")).strip() not in ("", "0"):
        t += f"\n↩️ Повернень: {r.get('return_count')}"
    return t

async def move_to_done(bot, r: dict):
    """Відповідь надано → з «Активних» у «Виконані» з позначкою «очікує підтвердження»"""
    await _safe_delete(bot, GROUP_CHAT_ID, r.get("message_id_group"))
    await _safe_delete(bot, GROUP_CHAT_ID, r.get("done_msg_id"))
    try:
        msg = await _send_any(bot, GROUP_CHAT_ID, done_text(r, "wait"), None,
                              r.get("answer_file_id", ""), r.get("answer_file_is_doc") == "1",
                              thread=GROUP_TOPIC_DONE)
        r["done_msg_id"] = str(msg.message_id)
    except Exception as e:
        logger.error(f"move_to_done: {e}")
        r["done_msg_id"] = ""
    r["message_id_group"] = ""
    update_fields(r["request_id"], {"done_msg_id": r["done_msg_id"], "message_id_group": ""})

async def done_mark(bot, r: dict, state: str):
    if r.get("done_msg_id"):
        await _edit_any(bot, GROUP_CHAT_ID, r["done_msg_id"], done_text(r, state),
                        is_media=bool(r.get("answer_file_id")))
    else:   # стара заявка без повідомлення у «Виконаних»
        await _safe_delete(bot, GROUP_CHAT_ID, r.get("message_id_group"))
        try:
            msg = await bot.send_message(chat_id=GROUP_CHAT_ID, text=done_text(r, state),
                                         message_thread_id=GROUP_TOPIC_DONE)
            update_fields(r["request_id"], {"done_msg_id": msg.message_id, "message_id_group": ""})
        except Exception as e:
            logger.error(f"done_mark: {e}")

def append_log(r: dict, line: str):
    log = str(r.get("chat_log", "")).strip()
    r["chat_log"] = (log + "\n" if log else "") + line
    update_fields(r["request_id"], {"chat_log": r["chat_log"]})

# ============ ФОРМА БРИГАДИРА ============
(F_DEPT, F_SUB, F_PRI, F_ORDER, F_PRODUCT, F_DETAILS, F_COMP_AMOUNT,
 F_DEADLINE, F_PHOTO, F_CONFIRM) = range(10)

FORM_KEYS = ("department", "sub_type", "sub_exec", "priority", "order_num", "product", "details",
             "comp_amount", "deadline", "photo_id", "photo_is_doc", "_last_q", "msgs_to_delete")
SKIP_HINT = "\n\n(або натисніть «⏭ Пропустити»)"

def track_msg(context, msg_id: int):
    context.user_data.setdefault("msgs_to_delete", []).append(msg_id)

async def delete_tracked(context, chat_id: int, keep: int = None):
    for m in context.user_data.pop("msgs_to_delete", []):
        if keep and m == keep:
            continue
        await _safe_delete(context.bot, chat_id, m)

def clear_form(context):
    for k in FORM_KEYS:
        context.user_data.pop(k, None)

def form_active(context) -> bool:
    return bool(context.user_data.get("department"))

async def ask(update: Update, context, text: str, rows=None, skip=False):
    rows = [list(r) for r in (rows or [])]
    if skip:
        text += SKIP_HINT
        rows.append([("⏭ Пропустити", "skip")])
    context.user_data["_last_q"] = (text, rows)
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(text, reply_markup=ikb(rows))
            track_msg(context, q.message.message_id)
            return
        except Exception as e:
            logger.warning(f"ask edit: {e}")
    msg = await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=ikb(rows))
    track_msg(context, msg.message_id)

async def resend_last(update: Update, context, prefix: str = ""):
    last = context.user_data.get("_last_q")
    if not last:
        return
    text, rows = last
    msg = await context.bot.send_message(chat_id=update.effective_chat.id, text=prefix + text, reply_markup=ikb(rows))
    track_msg(context, msg.message_id)

def take_text(update: Update, context) -> str:
    track_msg(context, update.message.message_id)
    return update.message.text.strip()

async def press_button_hint(update: Update, context):
    track_msg(context, update.message.message_id)
    await resend_last(update, context, prefix="👆 Будь ласка, оберіть варіант кнопкою.\n\n")

async def photo_hint(update: Update, context):
    track_msg(context, update.message.message_id)
    await resend_last(update, context, prefix="📎 Очікую фото або документ.\n\n")

def dept_rows():
    return [[(DEPTS[d]["btn"], f"dept|{d}")] for d in DEPT_ORDER]

# --- незавершена заявка ---
async def draft_guard(update: Update, context):
    if update.callback_query:
        await update.callback_query.answer("Спочатку завершіть або скасуйте поточну заявку")
    if update.message:
        track_msg(context, update.message.message_id)
    dept = context.user_data.get("department", "")
    msg = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"⚠️ У вас є незавершена заявка{f' «{dept}»' if dept else ''}.\n\n"
             f"Завершіть її або скасуйте, щоб почати нову.",
        reply_markup=ikb([[("▶️ Продовжити заповнення", "draft_continue")],
                          [("🗑 Скасувати заявку", "draft_cancel")]]))
    track_msg(context, msg.message_id)
    return None

async def draft_continue(update: Update, context):
    q = update.callback_query
    await q.answer()
    last = context.user_data.get("_last_q")
    if last:
        await ask(update, context, last[0], last[1])
    return None

async def draft_cancel(update: Update, context):
    q = update.callback_query
    await q.answer("Заявку скасовано")
    await delete_tracked(context, q.message.chat_id, keep=q.message.message_id)
    clear_form(context)
    await _safe_delete(context.bot, q.message.chat_id, q.message.message_id)
    await send_screen(context, q.message.chat_id, q.from_user.username or "",
                      "🗑 Незавершену заявку скасовано. Оберіть дію 👇")
    return ConversationHandler.END

# --- кроки ---
async def new_request(update: Update, context):
    """Кнопка «📝 Нова заявка» або /new"""
    uname = update.effective_user.username or ""
    if is_staff(uname) and uname != ADMIN_USERNAME:
        await screen(update, context, "Ця кнопка для бригадирів. Ваші задачі — «📋 Мої задачі» 👇")
        return ConversationHandler.END
    clear_form(context)
    await screen(update, context, "Оберіть тип запиту:", rows=dept_rows())
    return F_DEPT

async def f_dept(update: Update, context):
    q = update.callback_query
    await q.answer()
    dept = q.data.split("|", 1)[1]
    clear_form(context)
    context.user_data["department"] = dept
    subs = SUBTYPES.get(dept, [])
    if not subs:
        context.user_data["sub_type"] = ""
        context.user_data["sub_exec"] = COMP_EXECUTOR
        return await ask_priority(update, context)
    rows = [[(name, f"sub|{i}")] for i, (name, _) in enumerate(subs)]
    rows.append([("⬅️ Назад", "back")])
    await ask(update, context, f"📌 {dept}\n\nОберіть підкатегорію:", rows)
    return F_SUB

async def f_sub(update: Update, context):
    q = update.callback_query
    await q.answer()
    if q.data == "back":
        clear_form(context)
        await ask(update, context, "Оберіть тип запиту:", dept_rows())
        return F_DEPT
    dept = context.user_data["department"]
    name, ex = SUBTYPES[dept][int(q.data.split("|")[1])]
    context.user_data["sub_type"] = name
    context.user_data["sub_exec"] = ex
    return await ask_priority(update, context)

async def ask_priority(update: Update, context):
    d = context.user_data
    label = d["department"] + (f" → {d['sub_type']}" if d.get("sub_type") else "")
    await ask(update, context, f"{label}\n\nОберіть пріоритет:",
              [[("🔴 Терміново", "pri|Терміново")], [("🟢 Звичайний", "pri|Звичайний")]])
    return F_PRI

async def f_pri(update: Update, context):
    q = update.callback_query
    await q.answer()
    context.user_data["priority"] = q.data.split("|")[1]
    await ask(update, context, "Введіть номер замовлення (наприклад: 838):")
    return F_ORDER

async def f_order(update: Update, context):
    context.user_data["order_num"] = take_text(update, context)
    await ask(update, context, "Введіть виріб (Шафа, Кухня, Вітальня):")
    return F_PRODUCT

async def f_product(update: Update, context):
    context.user_data["product"] = take_text(update, context)
    dept = context.user_data["department"]
    if dept == "Компенсація":
        await ask(update, context, "За що компенсація (замір, дорога, бензин, покупка тощо):")
    elif dept == "Дати":
        await ask(update, context, "Що саме уточнити:")
    else:
        await ask(update, context, "Деталі запиту (артикул, кількість, опис):")
    return F_DETAILS

async def f_details(update: Update, context):
    context.user_data["details"] = take_text(update, context)
    if context.user_data["department"] == "Компенсація":
        await ask(update, context, "💰 Сума до компенсації, грн:")
        return F_COMP_AMOUNT
    return await ask_deadline(update, context)

async def f_comp_amount(update: Update, context):
    txt = take_text(update, context)
    v = parse_amount(txt)
    if v is None or v == 0:
        await resend_last(update, context, prefix="⚠️ Введіть суму числом, наприклад 450 або 1250,50\n\n")
        return F_COMP_AMOUNT
    context.user_data["comp_amount"] = amount_str(v)
    await ask(update, context, "📎 Додайте фото чеку:", skip=True)
    return F_PHOTO

async def ask_deadline(update: Update, context, error: bool = False):
    today = now_kyiv().date()
    rows = [[("Сьогодні", "dl|" + today.strftime("%d.%m.%Y")),
             ("Завтра",   "dl|" + (today + timedelta(days=1)).strftime("%d.%m.%Y"))],
            [("Післязавтра", "dl|" + (today + timedelta(days=2)).strftime("%d.%m.%Y"))]]
    text = ("⚠️ Не розпізнав дату або вона в минулому.\n\n" if error else "") + \
           "📅 До якої дати потрібно?\nНапишіть дату (наприклад 05.01) або оберіть кнопкою:"
    if error:
        context.user_data["_last_q"] = (text, rows)
        await resend_last(update, context)
    else:
        await ask(update, context, text, rows)
    return F_DEADLINE

async def f_deadline_text(update: Update, context):
    dl = parse_deadline(take_text(update, context))
    if not dl:
        return await ask_deadline(update, context, error=True)
    context.user_data["deadline"] = dl
    await ask(update, context, "📎 Прикріпіть фото або документ (необов'язково):", skip=True)
    return F_PHOTO

async def f_deadline_btn(update: Update, context):
    q = update.callback_query
    await q.answer()
    context.user_data["deadline"] = q.data.split("|")[1]
    await ask(update, context, "📎 Прикріпіть фото або документ (необов'язково):", skip=True)
    return F_PHOTO

async def f_photo(update: Update, context):
    track_msg(context, update.message.message_id)
    if update.message.photo:
        context.user_data["photo_id"], context.user_data["photo_is_doc"] = update.message.photo[-1].file_id, False
    elif update.message.document:
        context.user_data["photo_id"], context.user_data["photo_is_doc"] = update.message.document.file_id, True
    return await show_confirm(update, context)

async def skip_photo(update: Update, context):
    q = update.callback_query
    if q:
        await q.answer()
        try:
            await q.edit_message_text("📎 Фото — пропущено")
        except Exception:
            pass
    elif update.message:
        track_msg(context, update.message.message_id)
    return await show_confirm(update, context)

async def show_confirm(update: Update, context):
    d = context.user_data
    text  = "📋 Перевірте заявку:\n\n"
    text += f"{'🔴' if d.get('priority') == 'Терміново' else '🟢'} {d.get('priority', '')}\n"
    text += f"📌 {d['department']}" + (f" → {d['sub_type']}" if d.get("sub_type") else "") + "\n"
    text += f"🔢 Замовлення: #{d.get('order_num', '')}\n"
    text += f"🪑 Виріб: {d.get('product', '')}\n"
    text += f"📝 {'За що' if d['department'] == 'Компенсація' else 'Деталі'}: {d.get('details', '')}\n"
    if d.get("comp_amount"):
        text += f"💰 Сума: {fmt_amount(d['comp_amount'])}\n"
    if d.get("deadline"):
        text += f"📅 Дедлайн: {d['deadline']}\n"
    if d.get("photo_id"):
        text += "📎 Фото/документ: додано\n"
    rows = [[("✅ Підтвердити", "confirm_yes")], [("✏️ Скасувати", "confirm_no")]]
    d["_last_q"] = (text, rows)
    await context.bot.send_message(chat_id=update.effective_chat.id, text=text, reply_markup=ikb(rows))
    return F_CONFIRM

async def confirm_no(update: Update, context):
    q = update.callback_query
    await q.answer()
    await delete_tracked(context, q.message.chat_id, keep=q.message.message_id)
    clear_form(context)
    await _safe_delete(context.bot, q.message.chat_id, q.message.message_id)
    await send_screen(context, q.message.chat_id, q.from_user.username or "", "Заявку скасовано. Оберіть дію 👇")
    return ConversationHandler.END

async def confirm_yes(update: Update, context):
    q = update.callback_query
    await q.answer()
    d, user = context.user_data, q.from_user
    if not d.get("department"):
        return ConversationHandler.END
    try:
        await q.edit_message_reply_markup(reply_markup=None)      # захист від подвійного натискання
    except Exception:
        pass
    await delete_tracked(context, q.message.chat_id, keep=q.message.message_id)

    now  = now_kyiv()
    rid  = next_id()
    dept = d["department"]
    ex   = d.get("sub_exec") or COMP_EXECUTOR
    r = {
        "request_id": rid, "created_at": fmt_dt(now), "department": dept,
        "sub_type": d.get("sub_type", ""), "priority": d.get("priority", "Звичайний"),
        "order_num": d.get("order_num", ""), "product": d.get("product", ""),
        "details": d.get("details", ""), "deadline": d.get("deadline", ""),
        "status": ST_NEW, "manager_comment": "", "updated_at": fmt_dt(now),
        "chat_id_master": str(user.id), "message_id_group": "", "logist_tag": tag(ex),
        "deadline_response": fmt_dt(add_work_minutes(now, DEPTS[dept]["sla"])),
        "reminder_count": "0", "master_name": user.full_name, "master_username": user.username or "",
        "source": SOURCE, "comp_amount": d.get("comp_amount", ""), "return_count": "0",
        "file_id": d.get("photo_id", "") or "", "file_is_doc": "1" if d.get("photo_is_doc") else "",
        "mgr_msg_id": str(q.message.message_id), "v2": "1",
    }
    append_request(r)
    clear_form(context)

    try:
        await q.edit_message_text(master_card_text(
            r, "🆕 Заявку прийнято — очікує МТЗ", f"Відповідальний: {tag(ex)}\nВідповідь прийде сюди."))
    except Exception as e:
        logger.error(f"confirm edit: {e}")

    await group_card(context.bot, r)
    await notify_executor(context, r)
    await send_screen(context, q.message.chat_id, user.username or "", "Оберіть наступну дію 👇")
    return ConversationHandler.END

async def cancel(update: Update, context):
    await delete_tracked(context, update.effective_chat.id)
    ui = context.user_data.get("ui_msgs", [])
    context.user_data.clear()
    context.user_data["ui_msgs"] = ui
    await screen(update, context, "Скасовано. Оберіть дію 👇")
    return ConversationHandler.END

# ============ ДІЇ МТЗ ============
def _rid(q) -> str:
    return q.data.split("|", 1)[1]

async def _staff_guard(q, context, r: dict, allow_closed=False) -> bool:
    """True — дію заблоковано (не МТЗ, заявку не знайдено або вже закрита)"""
    uname = q.from_user.username or ""
    if not is_staff(uname):
        await q.answer("Ця кнопка для МТЗ", show_alert=True)
        return True
    if not r:
        await q.answer("Заявку не знайдено", show_alert=True)
        return True
    if not allow_closed and str(r.get("status", "")).lower() in CLOSED_STATUSES:
        who = r.get("logist_name") or "інший співробітник"
        await q.answer(f"Заявку {r['request_id']} вже закрито ({who}). Картку прибрано.", show_alert=True)
        await _safe_delete(context.bot, q.message.chat_id, q.message.message_id)
        return True
    if form_active(context):
        await q.answer("Спочатку завершіть або скасуйте свою незавершену заявку (/cancel)", show_alert=True)
        return True
    return False

def _master_status_line(r: dict) -> str:
    st = str(r.get("status", "")).lower()
    if st == ST_WORK.lower():
        return f"🔄 Взято в роботу — {r.get('logist_name', '')}"
    if st == ST_PURCHASE.lower():
        return "📦 Матеріалу немає на складі — закуповуємо"
    if st == ST_BACK.lower():
        return "↩️ Повернуто в роботу МТЗ"
    if r.get("purchase_note") and st == ST_NEW.lower():
        return "📦 Матеріал закуплено — очікує видачі"
    return "🆕 Заявку прийнято — очікує МТЗ"

async def _drop_prompt(context, chat_id):
    await _safe_delete(context.bot, chat_id, context.user_data.pop("staff_prompt_msg", None))

async def _set_prompt(q, context, text: str, rows=None):
    context.user_data["staff_prompt_msg"] = q.message.message_id
    await _edit_any(context.bot, q.message.chat_id, q.message.message_id, text, ikb(rows),
                    is_media=not bool(q.message.text))

# --- ▶️ Взяти в роботу ---
async def act_take(update: Update, context):
    q = update.callback_query
    r = get_row(_rid(q))
    if await _staff_guard(q, context, r):
        return
    await q.answer("Взято в роботу")
    await _do_take(context, r, q.from_user, q.message)

async def _do_take(context, r: dict, user, card_msg=None):
    now = now_kyiv()
    fields = {"logist_name": user.full_name, "logist_username": user.username or "",
              "taken_at": fmt_dt(now), "updated_at": fmt_dt(now)}
    if not str(r.get("logist_reaction_min", "")).strip():
        fields["logist_reaction_min"] = calc_work_minutes(parse_dt(r.get("created_at")), now)
    if str(r.get("status", "")).lower() in (ST_NEW.lower(), ST_BACK.lower()):
        fields["status"] = ST_WORK
    r.update({k: str(v) for k, v in fields.items()})
    update_fields(r["request_id"], fields)
    if card_msg is not None:
        m = get_staff_msgs(r)
        m[str(card_msg.chat_id)] = card_msg.message_id
        set_staff_msgs(r, m)
        await _edit_any(context.bot, card_msg.chat_id, card_msg.message_id,
                        staff_card_text(r) + f"\n\n▶️ Взято о {now.strftime('%H:%M')} — {user.full_name}",
                        ikb(exec_rows(r, taken=True)), is_media=not bool(card_msg.text))
    if ADMIN_CHAT_ID and (card_msg is None or card_msg.chat_id != ADMIN_CHAT_ID):
        mid = get_staff_msgs(r).get(str(ADMIN_CHAT_ID))
        if mid:
            await _edit_any(context.bot, ADMIN_CHAT_ID, mid,
                            staff_card_text(r) + f"\n\n🔄 Взяв(ла): {user.full_name}",
                            ikb(admin_rows(r["request_id"])), is_media=bool(r.get("file_id")))
    await group_card(context.bot, r)
    await master_card(context.bot, r, master_card_text(r, _master_status_line(r)))

# --- ✅ Виконано / ✅ Закуплено / ✍️ Відповісти самому → закриття ---
async def act_close(update: Update, context):
    q = update.callback_query
    r = get_row(_rid(q))
    if await _staff_guard(q, context, r):
        return
    await q.answer()
    mode = "purchase" if q.data.startswith("bought|") else ("admin" if q.data.startswith("areply|") else "exec")
    if mode == "admin" and (q.from_user.username or "") != ADMIN_USERNAME:
        return
    if mode != "admin" and str(r.get("status", "")).lower() == ST_NEW.lower():
        await _do_take(context, r, q.from_user)          # «Виконано» одразу з нової картки
    dept = r.get("department", "")
    context.user_data["close"] = {"rid": r["request_id"], "mode": mode, "dept": dept, "stage": "text",
                                  "answer": "", "amount": None, "file_id": "", "is_doc": False}
    hint = CLOSE_HINT["purchase"] if mode == "purchase" else CLOSE_HINT.get(dept, "Опишіть, що зроблено")
    title = {"purchase": "📦 Закупівля", "admin": "✍️ Відповідь", "exec": "✅ Виконання"}[mode]
    await _set_prompt(q, context, f"{title} — {r['request_id']}\n#{r.get('order_num', '')} {r.get('product', '')}\n\n"
                                  f"1️⃣ {hint}:")

def _needs_amount(c: dict) -> bool:
    return c["mode"] == "purchase" or c["dept"] in AMOUNT_DEPTS

async def close_ask_amount(update: Update, context, error=False):
    c = context.user_data["close"]
    c["stage"] = "amount"
    r = get_row(c["rid"])
    text = ("⚠️ Не вдалося розпізнати суму. Введіть число, наприклад 1250 або 1250,50\n\n" if error else "")
    label = {"purchase": "вартість закупівлі", "Компенсація": "сума виплати", "Підряд": "вартість послуги"}
    text += f"2️⃣ 💰 {label.get(c['mode']) or label.get(c['dept'], 'сума')}, грн?\nВведіть суму або натисніть кнопку:"
    rows = []
    if c["dept"] == "Компенсація" and r.get("comp_amount"):
        rows.append([(f"💰 Як у заявці: {fmt_amount(r['comp_amount'])}", "close_same")])
    rows.append([("🚫 Без витрат", "staff_skip")])
    await screen(update, context, text, rows=rows)

async def close_ask_file(update: Update, context):
    c = context.user_data["close"]
    if c["mode"] == "purchase" or c.get("file_id"):
        return await close_finish(update, context)
    c["stage"] = "file"
    await screen(update, context, "3️⃣ 📎 Прикріпіть фото або документ (накладна, чек, ТТН)\nабо закрийте без файлу:",
                 rows=[[("⏭ Закрити без файлу", "staff_skip")]])

async def close_text(update: Update, context):
    c, text = context.user_data["close"], (update.message.text or "").strip()
    if c["stage"] == "text":
        c["answer"] = text
        if _needs_amount(c):
            return await close_ask_amount(update, context)
        return await close_ask_file(update, context)
    if c["stage"] == "amount":
        v = parse_amount(text)
        if v is None:
            return await close_ask_amount(update, context, error=True)
        c["amount"] = v
        return await close_ask_file(update, context)
    await screen(update, context, "📎 Очікую фото/документ або натисніть «Закрити без файлу».",
                 rows=[[("⏭ Закрити без файлу", "staff_skip")]])

async def close_file(update: Update, context, file_id, is_doc, caption):
    c = context.user_data["close"]
    c["file_id"], c["is_doc"] = file_id, is_doc
    if c["stage"] == "text":
        if caption:
            c["answer"] = caption
            if _needs_amount(c):
                return await close_ask_amount(update, context)
            return await close_finish(update, context)
        await screen(update, context, "📎 Файл додано. Тепер опишіть текстом, що зроблено:")
        return
    if c["stage"] == "amount":
        v = parse_amount(caption) if caption else None
        if v is None:
            return await close_ask_amount(update, context)
        c["amount"] = v
    return await close_finish(update, context)

async def close_skip(update: Update, context):
    c = context.user_data["close"]
    if c["stage"] == "text":
        await screen(update, context, "✍️ Опис обов'язковий — напишіть, що зроблено:")
    elif c["stage"] == "amount":
        c["amount"] = 0.0
        await close_ask_file(update, context)
    else:
        await close_finish(update, context)

async def close_same(update: Update, context):
    q = update.callback_query
    await q.answer()
    c = context.user_data.get("close")
    if not c:
        return
    r = get_row(c["rid"])
    c["amount"] = parse_amount(r.get("comp_amount", "")) or 0.0
    await close_ask_file(update, context)

async def sync_other_staff(context, r: dict, actor_chat: int, actor_name: str, action: str):
    """Хтось закрив/передав заявку → у інших МТЗ скидаємо незавершений крок і прибираємо картки"""
    rid   = r["request_id"]
    cards = get_staff_msgs(r)
    targets = set(STAFF_CHAT_IDS.values()) | ({ADMIN_CHAT_ID} if ADMIN_CHAT_ID else set())
    for cid in targets:
        if cid == actor_chat:
            continue
        ud = context.application.user_data[cid]
        had = False
        for key in ("close", "buy", "ask"):
            st = ud.get(key)
            if st and st.get("rid") == rid:
                ud.pop(key, None)
                had = True
        if had:
            await _safe_delete(context.bot, cid, ud.pop("staff_prompt_msg", None))
        if had or (str(cid) in cards and cid != ADMIN_CHAT_ID):
            await screen_for(context, cid, f"ℹ️ {rid}: {actor_name} {action} — від вас дій не потрібно.")

async def close_finish(update: Update, context):
    c = context.user_data.pop("close", {})
    chat, user = update.effective_chat.id, update.effective_user
    r = get_row(c.get("rid", ""))
    if not r or str(r.get("status", "")).lower() in CLOSED_STATUSES:
        await _drop_prompt(context, chat)
        await screen(update, context, f"ℹ️ {c.get('rid')}: заявку вже закрито іншим співробітником.")
        return
    now = now_kyiv()

    if c["mode"] == "purchase":
        note = f"{r.get('purchase_note', '')} → закуплено: {c['answer']}".strip(" →")
        fields = {"status": ST_NEW, "purchase_note": note, "logist_tag": tag(MILA),
                  "amount": amount_str(c["amount"]) if c["amount"] is not None else r.get("amount", ""),
                  "reminder_count": "0", "deadline_response": fmt_dt(add_work_minutes(now, DEPTS["Склад"]["sla"])),
                  "updated_at": fmt_dt(now), "logist_name": "", "logist_username": "", "taken_at": ""}
        r.update({k: str(v) for k, v in fields.items()})
        update_fields(r["request_id"], fields)
        append_log(r, f"📦 {user.full_name}: закуплено — {c['answer']}")
        await sync_other_staff(context, r, chat, user.full_name, "закрив(ла) закупівлю")
        await staff_cards_delete(context.bot, r)
        await _drop_prompt(context, chat)
        await notify_executor(context, r, prefix="📦 Матеріал закуплено — видайте бригадиру")
        await group_card(context.bot, r)
        await master_card(context.bot, r, master_card_text(r, _master_status_line(r)))
        await screen(update, context, f"✅ {r['request_id']}: закупівлю закрито, заявка повернулась Мілі на видачу.")
        return

    created = parse_dt(r.get("created_at"))
    sla_dt  = parse_dt(r.get("deadline_response"))
    fields = {
        "status": ST_WAIT, "manager_comment": c["answer"],
        "responded_at": fmt_dt(now), "response_time_min": calc_work_minutes(created, now),
        "is_overdue": "Так" if sla_dt and now > sla_dt and not r.get("taken_at") else "Ні",
        "logist_name": ADMIN_NAME if c["mode"] == "admin" else user.full_name,
        "logist_username": user.username or "", "updated_at": fmt_dt(now),
        "answer_file_id": c.get("file_id", ""), "answer_file_is_doc": "1" if c.get("is_doc") else "",
    }
    if c["amount"] is not None:
        fields["amount"] = amount_str(c["amount"])
    r.update({k: str(v) for k, v in fields.items()})
    update_fields(r["request_id"], fields)

    await sync_other_staff(context, r, chat, fields["logist_name"], "закрив(ла) заявку")
    await staff_cards_delete(context.bot, r)
    await _drop_prompt(context, chat)
    await move_to_done(context.bot, r)
    await master_card(context.bot, r,
                      master_card_text(r, "⏳ Виконано — підтвердіть!", f"✅ Що зроблено:\n{result_text(r)}"),
                      rows=[[("✅ Виконано, дякую!", f"ok|{r['request_id']}")],
                            [("❌ Не вирішено", f"nok|{r['request_id']}")]],
                      file_id=c.get("file_id", ""), is_doc=c.get("is_doc", False))
    await screen(update, context, f"✅ {r['request_id']}: відповідь надіслано бригадиру, заявка у «Виконаних».")

# --- 📦 Немає на складі — на закупку (Міла) ---
async def act_buy(update: Update, context):
    q = update.callback_query
    r = get_row(_rid(q))
    if await _staff_guard(q, context, r):
        return
    await q.answer()
    context.user_data["buy"] = {"rid": r["request_id"]}
    await _set_prompt(q, context, f"📦 {r['request_id']} — передати на закупівлю\n\n"
                                  f"Напишіть, що саме і скільки потрібно докупити:")

async def buy_text(update: Update, context):
    st = context.user_data.pop("buy", {})
    chat, user, text = update.effective_chat.id, update.effective_user, update.message.text.strip()
    r = get_row(st.get("rid", ""))
    if not r or str(r.get("status", "")).lower() in CLOSED_STATUSES:
        await _drop_prompt(context, chat)
        await screen(update, context, "ℹ️ Заявку вже закрито.")
        return
    now = now_kyiv()
    fields = {"status": ST_PURCHASE, "purchase_note": text, "logist_tag": tag(PURCHASE_EXECUTOR),
              "reminder_count": "0", "deadline_response": fmt_dt(add_work_minutes(now, 240)),
              "updated_at": fmt_dt(now), "logist_name": "", "logist_username": "", "taken_at": ""}
    r.update({k: str(v) for k, v in fields.items()})
    update_fields(r["request_id"], fields)
    append_log(r, f"📦 {user.full_name}: немає на складі — {text}")
    await sync_other_staff(context, r, chat, user.full_name, "передав(ла) на закупівлю")
    await staff_cards_delete(context.bot, r)
    await _drop_prompt(context, chat)
    await notify_executor(context, r, prefix="📦 Потрібна закупівля для видачі бригадиру")
    await group_card(context.bot, r)
    await master_card(context.bot, r, master_card_text(r, _master_status_line(r), f"📦 {text}"))
    await screen(update, context, f"📦 {r['request_id']}: передано на закупівлю {tag(PURCHASE_EXECUTOR)}. "
                                  f"Після закупівлі заявка повернеться до вас.")

# --- ❓ Уточнити у бригадира ---
async def act_ask(update: Update, context):
    q = update.callback_query
    r = get_row(_rid(q))
    if await _staff_guard(q, context, r):
        return
    await q.answer()
    context.user_data["ask"] = {"rid": r["request_id"]}
    await _set_prompt(q, context, f"❓ {r['request_id']} — питання бригадиру {r.get('master_name', '')}\n\n"
                                  f"Напишіть питання:")

async def _send_question(context, r: dict, asker_name: str, asker_chat, question: str):
    append_log(r, f"❓ {asker_name}: {question}")
    if asker_chat:
        update_fields(r["request_id"], {"ask_from": asker_chat})
    await group_card(context.bot, r)
    await master_card(context.bot, r, master_card_text(r, f"❓ Питання від МТЗ ({asker_name})", f"«{question}»"),
                      rows=[[("✍️ Відповісти", f"answer|{r['request_id']}")]])

async def ask_text(update: Update, context):
    st = context.user_data.pop("ask", {})
    chat, user, text = update.effective_chat.id, update.effective_user, update.message.text.strip()
    r = get_row(st.get("rid", ""))
    if not r:
        await screen(update, context, "Заявку не знайдено")
        return
    await _send_question(context, r, user.full_name, chat, text)
    # картка того, хто питав, — знову з кнопками
    await staff_card(context.bot, r, chat, staff_card_text(r, prefix="❓ Питання надіслано, чекаємо відповідь"),
                     exec_rows(r, taken=str(r.get("status", "")).lower() != ST_NEW.lower())
                     if chat != ADMIN_CHAT_ID else admin_rows(r["request_id"]))
    await _drop_prompt(context, chat)
    await screen(update, context, f"❓ {r['request_id']}: питання надіслано бригадиру.")

# --- Репліка МТЗ у групі на картку заявки = питання бригадиру ---
async def group_reply(update: Update, context):
    msg = update.message
    if not msg or not msg.reply_to_message or msg.chat.id != GROUP_CHAT_ID:
        return
    if not is_staff(msg.from_user.username or ""):
        return
    replied = str(msg.reply_to_message.message_id)
    r = next((x for x in all_records() if str(x.get("message_id_group", "")) == replied
              and str(x.get("status", "")).lower() in OPEN_STATUSES), None)
    if not r:
        return
    asker_chat = STAFF_CHAT_IDS.get(msg.from_user.username or "") or (
        ADMIN_CHAT_ID if (msg.from_user.username or "") == ADMIN_USERNAME else "")
    await _safe_delete(context.bot, GROUP_CHAT_ID, msg.message_id)
    await _send_question(context, r, msg.from_user.full_name, asker_chat, msg.text or "")

# ============ ДІЇ БРИГАДИРА ============
async def act_answer(update: Update, context):
    q = update.callback_query
    rid = _rid(q)
    if form_active(context):
        await q.answer("Спочатку завершіть або скасуйте незавершену заявку (/cancel)", show_alert=True)
        return
    await q.answer()
    context.user_data["answer"] = {"rid": rid, "prompt": q.message.message_id}
    await _edit_any(context.bot, q.message.chat_id, q.message.message_id,
                    f"✍️ Відповідь на питання МТЗ по {rid}:\n\nНапишіть відповідь:",
                    is_media=not bool(q.message.text))

async def answer_text(update: Update, context):
    st = context.user_data.pop("answer", {})
    text = update.message.text.strip()
    await _safe_delete(context.bot, update.effective_chat.id, update.message.message_id)
    r = get_row(st.get("rid", ""))
    if not r:
        return
    append_log(r, f"💬 Бригадир: {text}")
    await group_card(context.bot, r)
    asker = str(r.get("ask_from", "")).strip()
    target = int(asker) if asker.lstrip("-").isdigit() else STAFF_CHAT_IDS.get(executor_of(r))
    if target and str(r.get("status", "")).lower() in OPEN_STATUSES:
        rows = admin_rows(r["request_id"]) if target == ADMIN_CHAT_ID else \
            exec_rows(r, taken=str(r.get("status", "")).lower() != ST_NEW.lower())
        await staff_card(context.bot, r, target, staff_card_text(r, prefix=f"💬 Відповідь бригадира: {text}"), rows)
    await master_card(context.bot, r, master_card_text(r, _master_status_line(r), "💬 Вашу відповідь передано МТЗ."))
    if st.get("prompt") and str(st["prompt"]) != str(r.get("mgr_msg_id")):
        await _safe_delete(context.bot, update.effective_chat.id, st["prompt"])

async def act_ok(update: Update, context):
    q = update.callback_query
    rid = q.data.split("|", 1)[1] if "|" in q.data else q.data.split("_")[1]     # ok|RID або старе done_RID_x
    r = get_row(rid)
    if not r:
        await q.answer("Заявку не знайдено", show_alert=True)
        return
    await q.answer("✅ Підтверджено. Дякуємо!")
    if str(r.get("status", "")).lower() not in (ST_DONE.lower(), ST_AUTO.lower()):
        now = now_kyiv()
        fields = {"status": ST_DONE, "confirmed_at": fmt_dt(now), "updated_at": fmt_dt(now)}
        if not r.get("responded_at"):
            fields["responded_at"] = fmt_dt(now)
        r.update(fields)
        update_fields(rid, fields)
        await done_mark(context.bot, r, "confirmed")
    await master_card_delete(context.bot, r, q.message.message_id)
    await staff_cards_delete(context.bot, r)

async def act_nok(update: Update, context):
    q = update.callback_query
    rid = q.data.split("|", 1)[1] if "|" in q.data else q.data.split("_")[1]     # nok|RID або старе reject_RID_x
    if form_active(context):
        await q.answer("Спочатку завершіть або скасуйте незавершену заявку (/cancel)", show_alert=True)
        return
    await q.answer()
    context.user_data["nok"] = {"rid": rid, "prompt": q.message.message_id}
    await _edit_any(context.bot, q.message.chat_id, q.message.message_id,
                    f"❌ {rid} — не вирішено\n\nНапишіть, що саме не так — МТЗ отримає коментар:",
                    is_media=not bool(q.message.text))

async def nok_text(update: Update, context):
    st = context.user_data.pop("nok", {})
    comment = update.message.text.strip()
    await _safe_delete(context.bot, update.effective_chat.id, update.message.message_id)
    r = get_row(st.get("rid", ""))
    if not r:
        return
    now = now_kyiv()
    rc = int(str(r.get("return_count") or "0") or 0) + 1
    fields = {"status": ST_BACK, "return_count": rc, "reminder_count": "0",
              "deadline_response": fmt_dt(add_work_minutes(now, DEPTS.get(r.get("department"), {"sla": 240})["sla"])),
              "updated_at": fmt_dt(now), "done_msg_id": "", "confirmed_at": "", "taken_at": ""}
    old_done = r.get("done_msg_id")
    r.update({k: str(v) for k, v in fields.items()})
    update_fields(r["request_id"], fields)
    append_log(r, f"❌ Бригадир: не вирішено — {comment}")
    await _safe_delete(context.bot, GROUP_CHAT_ID, old_done)
    r["message_id_group"] = ""
    await group_card(context.bot, r)
    await notify_executor(context, r, prefix=f"❌ Бригадир повернув заявку: {comment}")
    await master_card(context.bot, r, master_card_text(r, _master_status_line(r), f"Ваш коментар: «{comment}»"))
    if st.get("prompt") and str(st["prompt"]) != str(r.get("mgr_msg_id")):
        await _safe_delete(context.bot, update.effective_chat.id, st["prompt"])

# ============ РОУТЕРИ ПОЗА ФОРМОЮ ============
async def staff_skip(update: Update, context):
    q = update.callback_query
    if q:
        await q.answer()
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    if "close" in context.user_data:
        await close_skip(update, context)
    else:
        await screen(update, context, "Немає кроку, який можна пропустити. Меню 👇")

async def private_text(update: Update, context):
    ud, text = context.user_data, update.message.text or ""
    if text in MENU_TEXTS:
        return await menu_router(update, context)
    for key, fn in (("close", close_text), ("buy", buy_text), ("ask", ask_text),
                    ("answer", answer_text), ("nok", nok_text)):
        if key in ud:
            return await fn(update, context)
    await screen(update, context, "Оберіть дію кнопками нижче 👇")

async def private_file(update: Update, context):
    m = update.message
    if m.photo:
        fid, is_doc = m.photo[-1].file_id, False
    elif m.document:
        fid, is_doc = m.document.file_id, True
    else:
        return
    if "close" in context.user_data:
        return await close_file(update, context, fid, is_doc, (m.caption or "").strip())
    await screen(update, context, "Файл не прив'язаний до заявки. Щоб подати заявку — «📝 Нова заявка» 👇")

# ============ СПИСКИ ТА МЕНЮ ============
async def menu_router(update: Update, context):
    t = update.message.text
    if t == BTN_MY:
        return await my_requests(update, context)
    if t == BTN_CLOSED:
        return await my_closed(update, context)
    if t == BTN_TASKS:
        return await my_tasks(update, context)
    if t == BTN_ALL:
        return await all_open(update, context)
    if t == BTN_REPORT:
        return await report_cmd(update, context)
    if t == BTN_NEW:
        return await screen(update, context, "Натисніть ще раз «📝 Нова заявка» 👇")

def _cut(text: str) -> str:
    return text if len(text) <= 4000 else text[:4000] + "\n…"

async def my_requests(update: Update, context):
    cid = str(update.effective_user.id)
    rows = [r for r in all_records() if str(r.get("chat_id_master", "")) == cid
            and str(r.get("status", "")).lower() in OPEN_STATUSES | {ST_WAIT.lower()}]
    if not rows:
        return await screen(update, context, "У вас немає відкритих заявок. 🎉")
    icons = {"нова": "🆕", "в роботі": "🔄", "закупівля": "📦", "повернено": "↩️", "очікує підтвердження": "⏳"}
    t = f"🔄 Ваші відкриті заявки ({len(rows)}):\n\n"
    for r in rows[-20:]:
        t += f"{icons.get(str(r.get('status')).lower(), '•')} {r['request_id']} — {dept_line(r)}\n"
        t += f"   #{r.get('order_num', '')} {r.get('product', '')} | {r.get('status', '')}\n"
        if r.get("deadline"):
            t += f"   📅 {r.get('deadline')}\n"
    t += "\nДеталі: /request REQ-XXXX"
    await screen(update, context, _cut(t))

async def my_closed(update: Update, context):
    cid = str(update.effective_user.id)
    rows = [r for r in all_records() if str(r.get("chat_id_master", "")) == cid
            and str(r.get("status", "")).lower() in (ST_DONE.lower(), ST_AUTO.lower())]
    if not rows:
        return await screen(update, context, "Закритих заявок ще немає.")
    t = f"✅ Останні закриті заявки:\n\n"
    for r in rows[-10:][::-1]:
        t += f"✅ {r['request_id']} — {dept_line(r)}\n   #{r.get('order_num', '')} {r.get('product', '')}\n"
        if r.get("manager_comment"):
            a = str(r["manager_comment"])
            t += f"   💬 {a[:80]}{'…' if len(a) > 80 else ''}\n"
        if fmt_amount(r.get("amount", "")):
            t += f"   💰 {fmt_amount(r.get('amount'))}\n"
    t += "\nДеталі: /request REQ-XXXX"
    await screen(update, context, _cut(t))

def _open_line(r: dict, now: datetime) -> str:
    overdue = ""
    dl = parse_dt(r.get("deadline_response"))
    if dl and now > dl and str(r.get("status", "")).lower() == ST_NEW.lower():
        overdue = " ⚠️ не взята"
    if r.get("deadline"):
        try:
            if datetime.strptime(r["deadline"], "%d.%m.%Y").date() < now.date():
                overdue += " ⏰ дедлайн минув"
        except Exception:
            pass
    return (f"{pri_icon(r)} {r['request_id']} [{r.get('status', '')}]{overdue}\n"
            f"   {dept_line(r)} | #{r.get('order_num', '')} {r.get('product', '')}\n")

async def my_tasks(update: Update, context):
    uname = update.effective_user.username or ""
    if not is_staff(uname):
        return await screen(update, context, "Меню 👇")
    now = now_kyiv()
    rows = [r for r in all_records() if executor_of(r) == uname
            and str(r.get("status", "")).lower() in OPEN_STATUSES]
    if not rows:
        return await screen(update, context, "🎉 У вас немає відкритих задач.")
    t = f"📋 Ваші задачі ({len(rows)}):\n\n" + "".join(_open_line(r, now) for r in rows)
    await screen(update, context, _cut(t))

async def all_open(update: Update, context):
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return await screen(update, context, "Меню 👇")
    now  = now_kyiv()
    recs = all_records()
    rows = [r for r in recs if str(r.get("status", "")).lower() in OPEN_STATUSES]
    wait = [r for r in recs if str(r.get("status", "")).lower() == ST_WAIT.lower()]
    t = f"📊 Відкриті заявки ({len(rows)}) на {now.strftime('%d.%m %H:%M')}\n"
    by = {}
    for r in rows:
        by.setdefault(executor_of(r) or "—", []).append(r)
    for ex, lst in sorted(by.items()):
        t += f"\n👷 {staff_name(ex)} — {len(lst)}\n" + "".join(_open_line(r, now) for r in lst)
    t += f"\n⏳ Очікують підтвердження бригадира: {len(wait)}"
    await screen(update, context, _cut(t))

async def request_detail(update: Update, context):
    if not context.args:
        return await screen(update, context, "Вкажіть номер: /request REQ-0001")
    rid = context.args[0].upper()
    r = get_row(rid)
    if not r:
        return await screen(update, context, f"Заявку {rid} не знайдено.")
    uname = update.effective_user.username or ""
    if str(r.get("chat_id_master", "")) != str(update.effective_user.id) and not is_staff(uname):
        return await screen(update, context, "Це не ваша заявка.")
    t = f"📋 {rid} — {r.get('status', '')}\n\n" + task_text(r)
    if r.get("purchase_note"):
        t += f"📦 Закупівля: {r.get('purchase_note')}\n"
    t += log_text(r)
    t += f"\n🕐 Подано: {r.get('created_at', '')}\n👷 Відповідальний: {tag(executor_of(r))}\n"
    if r.get("responded_at"):
        t += f"✅ Відповідь: {r.get('responded_at')}\n"
    res = result_text(r)
    if res:
        t += f"\n✅ Що зроблено:\n{res}"
    await screen(update, context, _cut(t))

# ============ ЗВІТИ ============
def build_digest_admin(recs: list, now: datetime) -> str:
    rows = [r for r in recs if str(r.get("status", "")).lower() in OPEN_STATUSES]
    wait = [r for r in recs if str(r.get("status", "")).lower() == ST_WAIT.lower()]
    t = f"☀️ Ранковий дайджест {now.strftime('%d.%m.%Y')}\n\nВідкритих: {len(rows)} | очікують підтвердження: {len(wait)}\n"
    by = {}
    for r in rows:
        by.setdefault(executor_of(r) or "—", []).append(r)
    for ex, lst in sorted(by.items()):
        bad = sum(1 for r in lst if "⚠️" in _open_line(r, now) or "⏰" in _open_line(r, now))
        t += f"\n👷 {staff_name(ex)}: {len(lst)}" + (f" (проблемних: {bad})" if bad else "") + "\n"
        for r in lst[:5]:
            t += "  " + _open_line(r, now).replace("\n   ", "\n     ")
    return _cut(t)

def build_week_report(recs: list, now: datetime) -> str:
    since = now - timedelta(days=7)
    week = [r for r in recs if (parse_dt(r.get("created_at")) or datetime.min) >= since]
    t  = f"📈 Звіт за тиждень {since.strftime('%d.%m')}–{now.strftime('%d.%m.%Y')}\n\n"
    t += f"Нових заявок: {len(week)}\n"
    by_dept = {}
    for r in week:
        by_dept[r.get("department", "?")] = by_dept.get(r.get("department", "?"), 0) + 1
    t += " · ".join(f"{d}: {n}" for d, n in by_dept.items()) + "\n"
    stats = {}
    for r in week:
        st = str(r.get("status", "")).lower()
        who = staff_name((r.get("logist_username") if st in CLOSED_STATUSES else "") or executor_of(r))
        s = stats.setdefault(who, {"all": 0, "closed": 0, "mins": [], "over": 0, "ret": 0, "auto": 0, "sum": 0.0, "open": 0})
        s["all"] += 1
        if st in CLOSED_STATUSES:
            s["closed"] += 1
            if str(r.get("response_time_min", "")).strip().isdigit():
                s["mins"].append(int(r["response_time_min"]))
        else:
            s["open"] += 1
        sla_dt = parse_dt(r.get("deadline_response"))
        if str(r.get("is_overdue", "")) == "Так" or (
                st in OPEN_STATUSES and not r.get("taken_at") and sla_dt and now > sla_dt):
            s["over"] += 1
        s["ret"]  += int(str(r.get("return_count") or "0") or 0) if str(r.get("return_count") or "0").isdigit() else 0
        s["auto"] += 1 if st == ST_AUTO.lower() else 0
        s["sum"]  += parse_amount(r.get("amount", "")) or 0
    t += "\n👷 По виконавцях:\n"
    for who, s in sorted(stats.items(), key=lambda x: -x[1]["all"]):
        avg = format_work_time(sum(s["mins"]) // len(s["mins"])) if s["mins"] else "—"
        t += (f"\n{who}: {s['all']} заявок, закрито {s['closed']}, відкрито {s['open']}\n"
              f"   ⏱ сер. час виконання: {avg} (роб.)\n"
              f"   ⚠️ прострочено реакцію: {s['over']} | ↩️ повернень: {s['ret']} | 🤖 автозакрито: {s['auto']}\n")
        if s["sum"]:
            t += f"   💰 витрачено: {fmt_amount(s['sum'])}\n"
    total = sum(s["sum"] for s in stats.values())
    if total:
        t += f"\n💰 Всього витрачено: {fmt_amount(total)}"
    return _cut(t)

async def report_cmd(update: Update, context):
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return await screen(update, context, "Меню 👇")
    await screen(update, context, build_week_report(all_records(), now_kyiv()))

# ============ ФОНОВИЙ ЦИКЛ: нагадування, автозакриття, дайджест, звіт ============
async def periodic_reports(app, now: datetime):
    today = now.strftime("%Y-%m-%d")
    if now.weekday() in WORK_DAYS and now.hour >= DIGEST_HOUR and meta_get("last_digest") != today:
        meta_set("last_digest", today)
        recs = all_records()
        if ADMIN_CHAT_ID:
            try:
                await app.bot.send_message(chat_id=ADMIN_CHAT_ID, text=build_digest_admin(recs, now))
            except Exception as e:
                logger.error(f"digest admin: {e}")
        for uname, cid in STAFF_CHAT_IDS.items():
            mine = [r for r in recs if executor_of(r) == uname and str(r.get("status", "")).lower() in OPEN_STATUSES]
            if mine:
                await screen_for(app, cid, f"☀️ Ваші відкриті задачі на {now.strftime('%d.%m')} ({len(mine)}):\n\n"
                                           + "".join(_open_line(r, now) for r in mine)[:3800])
    if now.weekday() == 0 and now.hour >= REPORT_HOUR and meta_get("last_week_report") != today:
        meta_set("last_week_report", today)
        if ADMIN_CHAT_ID:
            try:
                await app.bot.send_message(chat_id=ADMIN_CHAT_ID, text=build_week_report(all_records(), now))
            except Exception as e:
                logger.error(f"week report: {e}")

async def check_requests(app):
    now = now_kyiv()
    for r in all_records():
        st  = str(r.get("status", "")).lower()
        rid = r.get("request_id", "")
        rc  = int(r.get("reminder_count") or 0) if str(r.get("reminder_count") or "0").isdigit() else 0
        sla = parse_dt(r.get("deadline_response"))
        try:
            # 1) нагадування виконавцю в особисті, далі — ескалація адміну
            if st in OPEN_STATUSES and not r.get("taken_at") and sla:
                mins = DEPTS.get(r.get("department"), {"sla": 240})["sla"]
                if rc == 0 and now > sla:
                    cid = STAFF_CHAT_IDS.get(executor_of(r))
                    if cid:
                        await staff_card(app.bot, r, cid,
                                         staff_card_text(r, prefix=f"⚠️ Нагадування: заявка {rid} без реакції"),
                                         exec_rows(r, taken=False))
                    update_fields(rid, {"reminder_count": 1})
                elif rc == 1 and now > add_work_minutes(sla, mins) and ADMIN_CHAT_ID:
                    await staff_card(app.bot, r, ADMIN_CHAT_ID,
                                     staff_card_text(r, prefix=f"🚨 {tag(executor_of(r))} не взяв(ла) заявку {rid} "
                                                               f"навіть після нагадування"),
                                     admin_rows(rid))
                    update_fields(rid, {"reminder_count": 2})
            # 2) автозакриття, якщо бригадир не підтвердив
            if st == ST_WAIT.lower():
                resp = parse_dt(r.get("responded_at"))
                if resp and now > add_work_minutes(resp, AUTO_CLOSE_WORK_MIN):
                    fields = {"status": ST_AUTO, "confirmed_at": fmt_dt(now), "updated_at": fmt_dt(now)}
                    r.update(fields)
                    update_fields(rid, fields)
                    await done_mark(app.bot, r, "auto")
                    await master_card_delete(app.bot, r)
                    mid = str(r.get("chat_id_master", ""))
                    if mid.lstrip("-").isdigit():
                        await screen_for(app, int(mid), f"🤖 Заявку {rid} закрито автоматично "
                                                        f"(не було підтвердження). Деталі: /request {rid}")
        except Exception as e:
            logger.error(f"check_requests {rid}: {e}")

async def background_loop(app):
    await asyncio.sleep(20)
    logger.info("Background loop started")
    while True:
        try:
            now = now_kyiv()
            await periodic_reports(app, now)
            await sync_manual_closes(app)
            if is_work_time():
                await check_requests(app)
        except Exception as e:
            logger.error(f"background loop: {e}")
        await asyncio.sleep(300)


# ============ РУЧНЕ ЗАКРИТТЯ (статус змінено в таблиці) ============
FINAL_MANUAL = {ST_DONE.lower(), ST_AUTO.lower(), "скасовано"}

async def sync_manual_closes(app):
    """Якщо в таблиці вручну поставили «Виконано» / «Виконано (авто)» / «Скасовано» —
    прибираємо заявку з «Активних», переносимо у «Виконані», чистимо картки."""
    for r in all_records():
        st  = str(r.get("status", "")).strip().lower()
        rid = r.get("request_id", "")
        if st not in FINAL_MANUAL:
            continue
        active = str(r.get("message_id_group", "")).strip()
        waiting_unconfirmed = r.get("done_msg_id") and not r.get("confirmed_at")
        if not active and not waiting_unconfirmed:
            continue
        try:
            state = "cancel" if st == "скасовано" else "manual"
            if active and active != "0":
                legacy_sklad = str(r.get("v2", "")) != "1" and r.get("department") == "Склад"
                if not legacy_sklad:
                    try:
                        await app.bot.delete_message(chat_id=GROUP_CHAT_ID, message_id=int(active))
                    except Exception:      # старше 48 год — видалити не можна, тоді редагуємо
                        await _edit_any(app.bot, GROUP_CHAT_ID, active, f"🗂 {rid} — закрито вручну",
                                        is_media=r.get("group_is_media") == "1")
            fields = {"message_id_group": "", "confirmed_at": fmt_dt(now_kyiv()), "updated_at": fmt_dt(now_kyiv())}
            if r.get("done_msg_id"):
                r.update(fields)
                await done_mark(app.bot, r, state)
            else:
                msg = await app.bot.send_message(chat_id=GROUP_CHAT_ID, text=done_text(r, state),
                                                 message_thread_id=GROUP_TOPIC_DONE)
                fields["done_msg_id"] = msg.message_id
            r.update({k: str(v) for k, v in fields.items()})
            update_fields(rid, fields)
            await staff_cards_delete(app.bot, r)
            if r.get("mgr_msg_id"):
                await master_card_delete(app.bot, r)
            if str(r.get("v2", "")) == "1":
                mid = str(r.get("chat_id_master", ""))
                if mid.lstrip("-").isdigit():
                    await screen_for(app, int(mid), f"{'🚫' if state == 'cancel' else '✅'} Заявку {rid} "
                                                    f"{'скасовано' if state == 'cancel' else 'закрито'} МТЗ.")
            await asyncio.sleep(2)
        except Exception as e:
            logger.error(f"sync_manual_closes {rid}: {e}")

async def close_cmd(update: Update, context):
    """/close REQ-0123 [коментар] — закрити заявку вручну"""
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return
    if not context.args:
        return await screen(update, context, "Формат: /close REQ-0123 коментар")
    rid, comment = context.args[0].upper(), " ".join(context.args[1:]) or "Закрито адміном"
    r = get_row(rid)
    if not r:
        return await screen(update, context, f"Заявку {rid} не знайдено.")
    fields = {"status": ST_DONE, "manager_comment": r.get("manager_comment") or comment,
              "logist_name": r.get("logist_name") or ADMIN_NAME, "responded_at": r.get("responded_at") or fmt_dt(now_kyiv())}
    update_fields(rid, fields)
    await screen(update, context, f"⏳ {rid}: закриваю…")
    await sync_manual_closes(context.application)
    await screen(update, context, f"✅ {rid} закрито і перенесено у «Виконані».")

async def cleanup_cmd(update: Update, context):
    """/cleanup 01.12.2026 — закрити всі відкриті заявки, подані ДО цієї дати"""
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return
    try:
        cutoff = datetime.strptime(context.args[0], "%d.%m.%Y")
    except Exception:
        return await screen(update, context, "Формат: /cleanup 01.12.2026 — закриє всі відкриті заявки, подані до цієї дати")
    targets = [r for r in all_records()
               if str(r.get("status", "")).lower() in OPEN_STATUSES | {ST_WAIT.lower()}
               and (parse_dt(r.get("created_at")) or datetime.max) < cutoff]
    await screen(update, context, f"⏳ Закриваю {len(targets)} заявок, поданих до {context.args[0]}… (кілька хвилин)")

    async def run():
        for r in targets:
            update_fields(r["request_id"], {"status": ST_AUTO,
                                            "manager_comment": r.get("manager_comment") or "Архівне закриття адміном"})
            await asyncio.sleep(1.5)
        await sync_manual_closes(context.application)
        try:
            await context.bot.send_message(chat_id=update.effective_chat.id,
                                           text=f"✅ Очищення завершено: закрито {len(targets)} заявок.")
        except Exception:
            pass
    asyncio.create_task(run())

# ============ МІГРАЦІЯ СТАРИХ ЗАЯВОК ============
def route_legacy(r: dict) -> str:
    dept, sub = r.get("department", ""), str(r.get("sub_type", ""))
    if dept == "Компенсація":
        return COMP_EXECUTOR
    for name, ex in SUBTYPES.get(dept, []):
        if sub.startswith(name):
            return ex
    return {"Склад": MILA, "Підряд": YEVHEN, "Дати": YULIA}.get(dept, YULIA)

async def migrate_legacy(app, report_chat=None):
    """Переносить відкриті заявки старої версії на нові картки з кнопками (один раз, ідемпотентно)"""
    done = 0
    for r in all_records():
        if str(r.get("v2", "")) == "1":
            continue
        st  = str(r.get("status", "")).strip().lower()
        rid = r.get("request_id", "")
        if st not in ("нова", "повернено", "в роботі", "очікує підтвердження"):
            continue
        try:
            if r.get("department") == "Склад" and str(r.get("message_id_group", "")).strip():
                # старі складські заявки лежали в особистому чаті Міли — в групі за цим номером їх не видаляємо
                r["message_id_group"] = ""
                update_fields(rid, {"message_id_group": ""})
            if st in ("нова", "повернено"):
                ex  = route_legacy(r)
                now = now_kyiv()
                fields = {"logist_tag": tag(ex), "status": ST_NEW if st == "нова" else ST_BACK, "v2": "1",
                          "reminder_count": "0", "source": r.get("source") or SOURCE,
                          "deadline_response": fmt_dt(add_work_minutes(now, DEPTS.get(r.get("department"), {"sla": 240})["sla"]))}
                r.update(fields)
                update_fields(rid, fields)
                old = r.get("message_id_group")
                if old and str(old) != "0":
                    try:
                        await app.bot.delete_message(chat_id=GROUP_CHAT_ID, message_id=int(old))
                    except Exception:
                        await _edit_any(app.bot, GROUP_CHAT_ID, old, f"➡️ {rid} перенесено на нову картку")
                r["message_id_group"] = ""
                await group_card(app.bot, r)
                await notify_executor(app, r)
                done += 1
            elif st in ("в роботі", "очікує підтвердження"):
                now = now_kyiv()
                fields = {"status": ST_WAIT, "v2": "1", "source": r.get("source") or SOURCE,
                          "logist_tag": tag(route_legacy(r)),
                          "responded_at": r.get("responded_at") or fmt_dt(now)}
                r.update(fields)
                update_fields(rid, fields)
                if not r.get("done_msg_id"):
                    await move_to_done(app.bot, r)
                done += 1
            else:
                continue
            await asyncio.sleep(8)          # не перевищити ліміти Google Sheets
        except Exception as e:
            logger.error(f"migrate {rid}: {e}")
    logger.info(f"Migration: {done} заявок перенесено")
    if report_chat:
        try:
            await app.bot.send_message(chat_id=report_chat, text=f"✅ Міграція: перенесено {done} відкритих заявок.")
        except Exception:
            pass

async def migrate_cmd(update: Update, context):
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return
    await screen(update, context, "⏳ Переношу старі відкриті заявки на нові картки… (кілька хвилин)")
    asyncio.create_task(migrate_legacy(context.application, update.effective_chat.id))

# ============ /start, /menu, /pushmenu ============
async def start(update: Update, context):
    global ADMIN_CHAT_ID
    user, uname = update.effective_user, update.effective_user.username or ""
    if uname == ADMIN_USERNAME:
        ADMIN_CHAT_ID = user.id
        save_chat_id("ADMIN", user.id)
        text = "👑 Меню адміністратора 👇"
    elif uname in STAFF_USERNAMES:
        STAFF_CHAT_IDS[uname] = user.id
        save_chat_id(f"STAFF_{uname}", user.id)
        text = "👷 Ви підключені як МТЗ. Заявки приходитимуть сюди карткою з кнопками.\nВаші задачі — «📋 Мої задачі» 👇"
    else:
        text = "👋 Вітаю! Щоб подати заявку — натисніть «📝 Нова заявка» внизу 👇"
    await screen(update, context, text)
    return ConversationHandler.END

async def show_menu(update: Update, context):
    await screen(update, context, "Меню 👇")

async def push_menu(update: Update, context):
    if (update.effective_user.username or "") != ADMIN_USERNAME:
        return
    ids = {str(r.get("chat_id_master", "")) for r in all_records()}
    ids = {int(i) for i in ids if i.lstrip("-").isdigit()} | set(STAFF_CHAT_IDS.values())
    ok = 0
    for cid in ids:
        try:
            await screen_for(context, cid, "📲 Бот оновлено — меню тепер завжди внизу 👇")
            ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await screen(update, context, f"Меню надіслано: {ok} з {len(ids)}")

async def legacy_admin_reply(update: Update, context):
    await update.callback_query.answer("Кнопка застаріла — скористайтесь новою карткою заявки "
                                       "(з'явиться після /migrate).", show_alert=True)

async def stale_button(update: Update, context):
    try:
        await update.callback_query.answer("Ця кнопка вже неактивна. Скористайтесь меню внизу 👇", show_alert=True)
    except Exception:
        pass

# ============ ЗАПУСК ============
async def post_init(app):
    logger.info("=== BOT STARTUP (v2) ===")
    ensure_headers()
    load_chat_ids()
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "Головне меню"), BotCommand("menu", "Показати кнопки меню"),
            BotCommand("cancel", "Скасувати поточну дію"), BotCommand("request", "Деталі заявки: /request REQ-0001"),
        ])
    except Exception as e:
        logger.error(f"set_my_commands: {e}")
    asyncio.create_task(background_loop(app))
    if os.environ.get("AUTO_MIGRATE", "1") == "1":
        asyncio.create_task(migrate_legacy(app))

def form_state(*handlers, buttons_only=False):
    hs = [
        CommandHandler("start", draft_guard),
        MessageHandler(MENU_FILTER, draft_guard),
        CallbackQueryHandler(draft_continue, pattern="^draft_continue$"),
        CallbackQueryHandler(draft_cancel,   pattern="^draft_cancel$"),
        CallbackQueryHandler(draft_guard,    pattern=r"^dept\|"),
    ]
    hs += list(handlers)
    if buttons_only:
        hs.append(MessageHandler(TEXT_IN, press_button_hint))
    return hs

def build_app(builder=None):
    builder = builder or Application.builder().token(BOT_TOKEN)
    app = builder.post_init(post_init).build()
    T = lambda fn: MessageHandler(TEXT_IN & filters.ChatType.PRIVATE, fn)

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Regex(f"^{re.escape(BTN_NEW)}$") & filters.ChatType.PRIVATE, new_request),
            CommandHandler("new", new_request),
            CallbackQueryHandler(f_dept, pattern=r"^dept\|"),
        ],
        states={
            F_DEPT: [CallbackQueryHandler(f_dept, pattern=r"^dept\|"),
                     MessageHandler(filters.Regex(f"^{re.escape(BTN_NEW)}$"), new_request),
                     MessageHandler(MENU_FILTER, menu_router), CommandHandler("start", start)],
            F_SUB:  form_state(CallbackQueryHandler(f_sub, pattern=r"^(sub\||back$)"), buttons_only=True),
            F_PRI:  form_state(CallbackQueryHandler(f_pri, pattern=r"^pri\|"), buttons_only=True),
            F_ORDER:   form_state(T(f_order)),
            F_PRODUCT: form_state(T(f_product)),
            F_DETAILS: form_state(T(f_details)),
            F_COMP_AMOUNT: form_state(T(f_comp_amount)),
            F_DEADLINE: form_state(CallbackQueryHandler(f_deadline_btn, pattern=r"^dl\|"), T(f_deadline_text)),
            F_PHOTO: form_state(
                MessageHandler(filters.PHOTO | filters.Document.ALL, f_photo),
                CommandHandler("skip", skip_photo),
                CallbackQueryHandler(skip_photo, pattern="^skip$"),
                MessageHandler(TEXT_IN, photo_hint)),
            F_CONFIRM: form_state(
                CallbackQueryHandler(confirm_yes, pattern="^confirm_yes$"),
                CallbackQueryHandler(confirm_no, pattern="^confirm_no$"), buttons_only=True),
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_message=False,
    )
    app.add_handler(conv)

    # Кнопки МТЗ
    app.add_handler(CallbackQueryHandler(act_take,  pattern=r"^take\|"))
    app.add_handler(CallbackQueryHandler(act_close, pattern=r"^(close|bought|areply)\|"))
    app.add_handler(CallbackQueryHandler(act_buy,   pattern=r"^buy\|"))
    app.add_handler(CallbackQueryHandler(act_ask,   pattern=r"^ask\|"))
    app.add_handler(CallbackQueryHandler(close_same, pattern="^close_same$"))
    app.add_handler(CallbackQueryHandler(staff_skip, pattern="^staff_skip$"))
    # Кнопки бригадира (+ старі кнопки done_/reject_)
    app.add_handler(CallbackQueryHandler(act_answer, pattern=r"^answer\|"))
    app.add_handler(CallbackQueryHandler(act_ok,     pattern=r"^(ok\||done_)"))
    app.add_handler(CallbackQueryHandler(act_nok,    pattern=r"^(nok\||reject_)"))
    app.add_handler(CallbackQueryHandler(legacy_admin_reply, pattern="^admin_reply_"))

    # Репліки МТЗ у групі на картку заявки
    app.add_handler(MessageHandler(filters.Chat(GROUP_CHAT_ID) & filters.REPLY & filters.TEXT, group_reply))

    # Команди
    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("menu",     show_menu))
    app.add_handler(CommandHandler("cancel",   cancel))
    app.add_handler(CommandHandler("request",  request_detail))
    app.add_handler(CommandHandler("myqueue",  my_tasks))
    app.add_handler(CommandHandler("mytasks",  my_requests))
    app.add_handler(CommandHandler("history",  my_closed))
    app.add_handler(CommandHandler("open",     all_open))
    app.add_handler(CommandHandler("report",   report_cmd))
    app.add_handler(CommandHandler("migrate",  migrate_cmd))
    app.add_handler(CommandHandler("close",    close_cmd))
    app.add_handler(CommandHandler("cleanup",  cleanup_cmd))
    app.add_handler(CommandHandler("pushmenu", push_menu))
    app.add_handler(CommandHandler("skip",     staff_skip))

    # Приватні повідомлення поза формою
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & MENU_FILTER, menu_router))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, private_text))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.PHOTO | filters.Document.ALL), private_file))

    app.add_handler(CallbackQueryHandler(stale_button))
    return app

def main():
    app = build_app()
    logger.info("Starting bot...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
