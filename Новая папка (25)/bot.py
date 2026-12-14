# ============================================================
#  Telegram-бот «Кто я / Проекты / Сотрудничество / Профиль / Подопечные»
#  aiogram 3.x (нужна свежая версия: pip install -U aiogram), SQLite, один файл
# ============================================================

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime
from html import escape

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineQuery, InlineQueryResultArticle,
    InputTextMessageContent, InlineKeyboardMarkup, InlineKeyboardButton,
    MessageEntity, User, ReactionTypeEmoji,
)

# ============================== НАСТРОЙКИ ==============================
BOT_TOKEN = "8941362834:AAEjjr8WBD4y7oEbfqQOvfET7SvVd0ERsH4"   # токен от @BotFather
ADMIN_ID = 6358456805                                          # ID админа
DB_PATH = "bot.db"
# =======================================================================

router = Router()

# ============================ База данных ==================================

def q(sql, params=(), one=False, all_=False):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        if one:
            r = cur.fetchone()
            return dict(r) if r else None
        if all_:
            return [dict(r) for r in cur.fetchall()]
        return cur.lastrowid
    finally:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            created_at TEXT,
            sent INTEGER DEFAULT 0,
            appeals INTEGER DEFAULT 0,
            greeted INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            url TEXT
        );
        CREATE TABLE IF NOT EXISTS vouches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT,
            name TEXT,
            username TEXT,
            amount TEXT,
            post_url TEXT
        );
        CREATE TABLE IF NOT EXISTS relay (
            msg_id INTEGER PRIMARY KEY,
            user_id INTEGER
        );
    """)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
    if "greeted" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN greeted INTEGER DEFAULT 0")
    conn.commit()
    conn.close()


def kv_get(key):
    r = q("SELECT value FROM kv WHERE key=?", (key,), one=True)
    return r["value"] if r else None


def kv_set(key, value):
    q("INSERT OR REPLACE INTO kv(key, value) VALUES(?, ?)", (key, value))


def kv_del(key):
    q("DELETE FROM kv WHERE key=?", (key,))


def ensure_user(u: User):
    q("INSERT OR IGNORE INTO users(id, username, full_name, created_at) VALUES(?,?,?,?)",
      (u.id, u.username, u.full_name, datetime.now().strftime("%d.%m.%Y %H:%M")))
    q("UPDATE users SET username=?, full_name=? WHERE id=?", (u.username, u.full_name, u.id))


def save_relay(msg_id, uid):
    q("INSERT OR REPLACE INTO relay(msg_id, user_id) VALUES(?, ?)", (msg_id, uid))


def relay_user(msg_id):
    r = q("SELECT user_id FROM relay WHERE msg_id=?", (msg_id,), one=True)
    return r["user_id"] if r else None


def vouches(kind):
    return q("SELECT * FROM vouches WHERE kind=? ORDER BY id", (kind,), all_=True)


KIND_NAMES = {"for_me": "🙋 Кто ручается за меня", "by_me": "🧾 За кого я ручаюсь"}

# ======================= Ожидание ввода от админа ==========================

PEND_KEY = "pend:admin"


def pend_get():
    raw = kv_get(PEND_KEY)
    return json.loads(raw) if raw else None


def pend_set(d):
    kv_set(PEND_KEY, json.dumps(d, ensure_ascii=False))


def pend_clear():
    kv_del(PEND_KEY)


async def admin_pending(message: Message) -> bool:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return False
    p = pend_get()
    return p is not None and p.get("action") != "bc_ready"


# ================ Текст + премиум эмодзи (нативные entities) ==================

def u16len(s):
    return len(s.encode("utf-16-le")) // 2


def ents(lst):
    return [e.model_dump(mode="json", exclude_none=True) for e in (lst or [])]


def ent_objs(lst):
    return [MessageEntity(**e) for e in (lst or [])]


def rich_of(m: Message):
    if m.text is not None:
        return m.text, ents(m.entities)
    return (m.caption or ""), ents(m.caption_entities)


def compose(header, rich, bold_header=False):
    text, ent = rich
    ht = header or ""
    hl = u16len(ht)
    sep = 2 if (ht and text) else 0
    shift = hl + sep
    out = []
    if ht and bold_header:
        out.append({"type": "bold", "offset": 0, "length": hl})
    for e in ent:
        d = dict(e)
        d["offset"] = e["offset"] + shift
        out.append(d)
    full = ht + ("\n\n" if sep else "") + text
    return full, out


MEDIA_ATTRS = ("photo", "video", "document", "animation", "audio", "voice")


def is_media(m: Message):
    return any(getattr(m, a) for a in MEDIA_ATTRS)


async def forward_one(bot, to_chat, src: Message, header="", bold_header=False):
    if src.text is None and not is_media(src):
        if header:
            await bot.send_message(to_chat, header)
        return await bot.copy_message(to_chat, src.chat.id, src.message_id)

    text, ent = compose(header, rich_of(src), bold_header)
    if src.text is not None:
        return await bot.send_message(to_chat, text, entities=ent_objs(ent) or None)
    return await bot.copy_message(to_chat, src.chat.id, src.message_id,
                                  caption=text or None,
                                  caption_entities=ent_objs(ent) or None)


def count_custom_emoji(ent):
    return sum(1 for e in ent if e.get("type") == "custom_emoji")


# ============================ Разделы (тексты) =============================

DEFAULT_SECTIONS = {
    "welcome": "Привет! Выбери раздел в меню 👇",
    "menu": "Главное меню 👇",
    "about": "👤 Кто я\n\nЗаполни этот текст в админ-панели.",
    "projects": "📂 Мои проекты:",
    "cooperation": "🤝 Напиши текст сотрудничества — я отвечу.",
    "write": "✉️ Выбери режим отправки:",
    "chat_start": "💬 Диалог открыт. Пиши сообщения — админ ответит.",
    "chat_end": "Диалог завершён.",
    "subs": "👥 Подопечные:",
}

SECTION_NAMES = {
    "welcome": "Приветствие (первый /start)",
    "menu": "Главное меню",
    "about": "Кто я",
    "projects": "Проекты",
    "cooperation": "Сотрудничество",
    "write": "Написать сообщение",
    "chat_start": "Начало диалога",
    "chat_end": "Конец диалога",
    "subs": "Подопечные",
}


def get_section(key):
    raw = kv_get(f"sec2:{key}")
    if raw:
        return json.loads(raw)
    return {"type": "text", "text": DEFAULT_SECTIONS.get(key, ""), "entities": [], "file_id": None}


def get_icon(key):
    raw = kv_get(f"icon:{key}")
    return json.loads(raw) if raw else None


def apply_icon(key, text, ent):
    """Эмодзи раздела ставится перед текстом; текст и эмодзи не влияют друг на друга."""
    ic = get_icon(key)
    if not ic or not ic.get("text"):
        return text, ent
    it = ic["text"]
    sep = " " if (text and it) else ""
    shift = u16len(it) + u16len(sep)
    out = [dict(e) for e in ic.get("entities", [])]
    for e in ent:
        d = dict(e)
        d["offset"] = e["offset"] + shift
        out.append(d)
    return it + sep + text, out


def render_section(key):
    s = get_section(key)
    text, ent = apply_icon(key, s.get("text") or "", s.get("entities") or [])
    if s.get("type", "text") == "text" and not text:
        text = "—"
    return s, text, ent


def content_from(m: Message):
    text, ent = rich_of(m)
    if m.photo:
        return {"type": "photo", "file_id": m.photo[-1].file_id, "text": text, "entities": ent}
    if m.video:
        return {"type": "video", "file_id": m.video.file_id, "text": text, "entities": ent}
    if m.animation:
        return {"type": "animation", "file_id": m.animation.file_id, "text": text, "entities": ent}
    if m.document:
        return {"type": "document", "file_id": m.document.file_id, "text": text, "entities": ent}
    if m.text is not None:
        return {"type": "text", "text": text, "entities": ent}
    return None


async def send_section(bot, chat_id, key, markup=None):
    s, text, ent = render_section(key)
    entities = ent_objs(ent) or None
    kind = s.get("type", "text")
    if kind == "text":
        await bot.send_message(chat_id, text, entities=entities, reply_markup=markup)
    else:
        sender = {
            "photo": bot.send_photo,
            "video": bot.send_video,
            "animation": bot.send_animation,
            "document": bot.send_document,
        }[kind]
        await sender(chat_id, s["file_id"], caption=text or None,
                     caption_entities=entities, reply_markup=markup)


# ============================ Кнопки и раскладки ===========================

DEFAULT_BUTTONS = {
    "write":    ("✉️ Написать сообщение", "m:write"),
    "about":    ("👤 Кто я", "m:about"),
    "projects": ("📂 Проекты", "m:projects"),
    "coop":     ("🤝 Сотрудничество", "m:coop"),
    "profile":  ("🙋 Профиль", "m:profile"),
    "subs":     ("👥 Подопечные", "m:subs"),
    "for_me":   ("🙋 Кто ручается за меня", "sub:for_me"),
    "by_me":    ("🧾 За кого я ручаюсь", "sub:by_me"),
    "norm":     ("👤 Обычно", "wr:norm"),
    "anon":     ("🕶 Анонимно", "wr:anon"),
    "end":      ("⛔ Завершить диалог", "chat:end"),
    "back":     ("⬅️ В меню", "m:home"),
}

DEFAULT_LAYOUTS = {
    "main":  [["write"], ["about", "projects"], ["coop"], ["profile", "subs"]],
    "subs":  [["for_me"], ["by_me"], ["back"]],
    "write": [["norm"], ["anon"], ["back"]],
    "chat":  [["end"]],
    "nav":   [["back"]],
}

KB_NAMES = {
    "main": "Главное меню",
    "subs": "Подопечные",
    "write": "Режим отправки",
    "chat": "Диалог",
    "nav": "Кнопка «Назад» в разделах",
}


def get_layout(name):
    raw = kv_get(f"kb:{name}")
    if raw:
        return json.loads(raw)
    rows = DEFAULT_LAYOUTS[name]
    return {
        "rows": [list(r) for r in rows],
        "buttons": {b: {"label": DEFAULT_BUTTONS[b][0], "action": DEFAULT_BUTTONS[b][1]}
                    for r in rows for b in r},
    }


def save_layout(name, lay):
    kv_set(f"kb:{name}", json.dumps(lay, ensure_ascii=False))


def make_button(b, callback_only=False):
    """Кнопка с премиум-иконкой (icon_custom_emoji_id, Bot API 9.4+), если она задана."""
    kw = {"text": b["label"]}
    if b.get("icon"):
        kw["icon_custom_emoji_id"] = b["icon"]
    if b["action"].startswith("url:"):
        kw["url"] = b["action"][4:]
    else:
        kw["callback_data"] = b["action"]
    return InlineKeyboardButton(**kw)


def kb_markup(name, pre=None, post=None):
    lay = get_layout(name)
    rows = [list(r) for r in (pre or [])]
    for row in lay["rows"]:
        r = []
        for bid in row:
            b = lay["buttons"].get(bid)
            if b:
                r.append(make_button(b))
        if r:
            rows.append(r)
    rows += [list(r) for r in (post or [])]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_markup(uid):
    post = [[InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="adm:home")]] if uid == ADMIN_ID else None
    return kb_markup("main", post=post)


def ikb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


def move_button(lay, bid, target_row):
    for row in lay["rows"]:
        if bid in row:
            row.remove(bid)
    lay["rows"] = [r for r in lay["rows"] if r]
    idx = target_row - 1
    if idx >= len(lay["rows"]):
        lay["rows"].append([bid])
    else:
        lay["rows"][max(idx, 0)].append(bid)


# ============================ Показ экранов ================================
# Нажатия кнопок меняют ТЕКУЩЕЕ сообщение, а не отправляют новое.

async def _replace(msg, factory):
    try:
        await msg.delete()
    except Exception:
        pass
    await factory()


async def show_text(cb: CallbackQuery, text, markup=None, html=False):
    msg = cb.message
    pm = "HTML" if html else None
    if msg.text is not None:
        try:
            await msg.edit_text(text, parse_mode=pm, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
    await _replace(msg, lambda: cb.bot.send_message(msg.chat.id, text, parse_mode=pm, reply_markup=markup))


async def show_section(cb: CallbackQuery, key, markup=None):
    s, text, ent = render_section(key)
    msg = cb.message
    if s.get("type", "text") == "text" and msg.text is not None:
        try:
            await msg.edit_text(text, entities=ent_objs(ent) or None, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
    await _replace(msg, lambda: send_section(cb.bot, msg.chat.id, key, markup))


# ============================ Списки людей =================================

def vouch_text(r):
    return (f"<b>{escape(r['name'])}</b>\n"
            f"👤 {escape(r['username'] or '—')}\n"
            f"💰 Сумма: {escape(r['amount'] or '—')}")


def vouch_list_html(kind):
    rows = vouches(kind)
    if not rows:
        return f"<b>{KIND_NAMES[kind]}</b>\n\nПока пусто."
    return f"<b>{KIND_NAMES[kind]}</b>\n\n" + "\n\n".join(vouch_text(r) for r in rows)


def vouch_post_rows(kind):
    return [[InlineKeyboardButton(text=f"🔗 {r['name']}", url=r["post_url"])]
            for r in vouches(kind) if r["post_url"]]


# ============================ Админ-экраны =================================

def admin_kb():
    return ikb([
        [("📝 Тексты и эмодзи", "adm:sections")],
        [("🔘 Кнопки и ряды", "adm:kbs")],
        [("📂 Проекты", "adm:projects")],
        [("🙋 Кто ручается за меня", "adm:vouch:for_me")],
        [("🧾 За кого я ручаюсь", "adm:vouch:by_me")],
        [("📢 Рассылка", "adm:broadcast")],
        [("📊 Статистика", "adm:stats")],
        [("👤 В меню", "m:home")],
    ])


def cancel_kb():
    return ikb([[("❌ Отмена", "adm:home")]])


def back_admin_kb():
    return ikb([[("⬅️ В админку", "adm:home")]])


def sections_screen():
    rows = [[(SECTION_NAMES[k], f"adm:secm:{k}")] for k in SECTION_NAMES]
    rows.append([("⬅️ В админку", "adm:home")])
    return "Выбери раздел:", ikb(rows)


def section_edit_screen(key):
    icon = get_icon(key)
    icon_text = icon["text"] if icon and icon.get("text") else "нет"
    text = (f"Раздел: {SECTION_NAMES[key]}\n"
            f"Эмодзи раздела: {icon_text}\n\n"
            "Текст и эмодзи меняются отдельно: смена одного не трогает другое.")
    markup = ikb([
        [("✏️ Текст и медиа", f"adm:sec:{key}")],
        [("🎨 Эмодзи раздела", f"adm:icon:{key}")],
        [("🗑 Убрать эмодзи", f"adm:iclear:{key}")],
        [("⬅️ К разделам", "adm:sections")],
    ])
    return text, markup


def kbs_screen():
    rows = [[(KB_NAMES[n], f"adm:kb:{n}")] for n in KB_NAMES]
    rows.append([("⬅️ В админку", "adm:home")])
    return "Выбери набор кнопок для редактирования:", ikb(rows)


def layout_view(name):
    lay = get_layout(name)
    lines = []
    for i, row in enumerate(lay["rows"], 1):
        labels = [lay["buttons"][b]["label"] for b in row if b in lay["buttons"]]
        lines.append(f"Ряд {i}: " + " | ".join(labels))
    text = f"⚙️ Раскладка: {KB_NAMES[name]}\n\n" + ("\n".join(lines) or "пусто")
    rows = []
    for row in lay["rows"]:
        r = [(lay["buttons"][b]["label"], f"adm:bt:{name}:{b}") for b in row if b in lay["buttons"]]
        if r:
            rows.append(r)
    rows.append([("➕ Добавить кнопку", f"adm:badd:{name}")])
    rows.append([("⬅️ К списку", "adm:kbs")])
    return text, ikb(rows)


def button_menu(name, bid):
    lay = get_layout(name)
    b = lay["buttons"][bid]
    icon = "есть" if b.get("icon") else "нет"
    text = f"Кнопка: {b['label']}\nДействие: {b['action']}\nПремиум-иконка: {icon}"
    markup = ikb([
        [("✏️ Название", f"adm:bl:{name}:{bid}")],
        [("🎨 Премиум-иконка", f"adm:bi:{name}:{bid}")],
        [("🗑 Убрать иконку", f"adm:bic:{name}:{bid}")],
        [("↔️ Переместить в ряд", f"adm:bm:{name}:{bid}")],
        [("🔗 Ссылка / действие", f"adm:ba:{name}:{bid}")],
        [("🗑 Удалить кнопку", f"adm:bd:{name}:{bid}")],
        [("⬅️ Назад", f"adm:kb:{name}")],
    ])
    return text, markup


def projects_screen():
    rows = q("SELECT * FROM projects ORDER BY id", all_=True)
    text = "📂 <b>Проекты</b>\n\n" + ("\n".join(
        f"• {escape(r['title'])} — {escape(r['url'])}" for r in rows) or "Пока нет.")
    kb = [[(f"❌ {r['title']}", f"adm:projdel:{r['id']}")] for r in rows]
    kb.append([("➕ Добавить проект", "adm:projadd")])
    kb.append([("⬅️ В админку", "adm:home")])
    return text, ikb(kb)


def vouch_screen(kind):
    rows = vouches(kind)
    text = f"<b>{KIND_NAMES[kind]}</b>\n\n" + ("\n\n".join(vouch_text(r) for r in rows) or "Пока пусто.")
    kb = [[(f"❌ {r['name']}", f"adm:vdel:{r['id']}")] for r in rows]
    kb.append([("➕ Добавить", f"adm:vadd:{kind}")])
    kb.append([("⬅️ В админку", "adm:home")])
    return text, ikb(kb)


# ================================ Состояния пользователя ======================

class UserSt(StatesGroup):
    chat = State()
    coop = State()


# ============================== Пересылка =====================================

async def relay(message: Message, anonymous: bool, tag: str = ""):
    user = message.from_user
    q("UPDATE users SET appeals = appeals + 1 WHERE id=?", (user.id,))
    if anonymous:
        header = f"🕶 Анонимное сообщение{tag}"
    else:
        header = f"✉️ От: {user.full_name} (@{user.username or '—'}) | ID {user.id}{tag}"
    sent = await forward_one(message.bot, ADMIN_ID, message, header, bold_header=True)
    save_relay(sent.message_id, user.id)


# ================================ Middleware ==================================

class Track(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if isinstance(event, Message) and event.from_user and event.from_user.id != ADMIN_ID:
            ensure_user(event.from_user)
            q("UPDATE users SET sent = sent + 1 WHERE id=?", (event.from_user.id,))
        return await handler(event, data)


# ================================ Команды =====================================

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    ensure_user(message.from_user)
    rec = q("SELECT greeted FROM users WHERE id=?", (message.from_user.id,), one=True)
    uid = message.from_user.id
    if rec and not rec["greeted"]:
        q("UPDATE users SET greeted=1 WHERE id=?", (uid,))
        await send_section(message.bot, message.chat.id, "welcome", menu_markup(uid))
    else:
        await send_section(message.bot, message.chat.id, "menu", menu_markup(uid))


@router.message(Command("menu"))
async def menu_cmd(message: Message, state: FSMContext):
    await state.clear()
    await send_section(message.bot, message.chat.id, "menu", menu_markup(message.from_user.id))


@router.message(Command("admin"), F.from_user.id == ADMIN_ID)
async def admin_panel(message: Message, state: FSMContext):
    await state.clear()
    pend_clear()
    await message.answer("⚙️ Админ-панель", reply_markup=admin_kb())


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    if message.from_user.id == ADMIN_ID:
        pend_clear()
    await send_section(message.bot, message.chat.id, "menu", menu_markup(message.from_user.id))


# ============================ Ввод админа ====================================

@router.message(admin_pending)
async def admin_input(message: Message):
    p = pend_get()
    act = p["action"]
    text = (message.text or "").strip()

    if act == "sec":
        content = content_from(message)
        if content is None:
            await message.answer("Не понял. Отправь текст или медиа.", reply_markup=cancel_kb())
            return
        kv_set(f"sec2:{p['key']}", json.dumps(content, ensure_ascii=False))
        pend_clear()
        n = count_custom_emoji(content.get("entities", []))
        await message.answer(f"✅ Текст сохранён. Премиум эмодзи в тексте: {n}. Так раздел выглядит:",
                             reply_markup=back_admin_kb())
        await send_section(message.bot, message.chat.id, p["key"], back_admin_kb())
        return

    if act == "icon":
        if text == "-":
            kv_del(f"icon:{p['key']}")
            pend_clear()
            await message.answer("✅ Эмодзи раздела убрано.", reply_markup=back_admin_kb())
            return
        if not text:
            await message.answer("Отправь эмодзи (можно премиум) или «-», чтобы убрать.",
                                 reply_markup=cancel_kb())
            return
        body, ent = rich_of(message)
        body = body.rstrip()
        kv_set(f"icon:{p['key']}", json.dumps({"text": body, "entities": ent}, ensure_ascii=False))
        pend_clear()
        n = count_custom_emoji(ent)
        await message.answer(f"✅ Эмодзи раздела сохранено. Премиум эмодзи: {n}. Так раздел выглядит:",
                             reply_markup=back_admin_kb())
        await send_section(message.bot, message.chat.id, p["key"], back_admin_kb())
        return

    if act == "bicon":
        ce = [e for e in (message.entities or []) if e.type == "custom_emoji"]
        if not ce:
            await message.answer("В сообщении нет премиум эмодзи. Отправь премиум эмодзи.",
                                 reply_markup=cancel_kb())
            return
        lay = get_layout(p["name"])
        if p["bid"] in lay["buttons"]:
            lay["buttons"][p["bid"]]["icon"] = ce[0].custom_emoji_id
            save_layout(p["name"], lay)
        pend_clear()
        await message.answer("✅ Премиум-иконка поставлена на кнопку. Обнови меню, чтобы увидеть её.",
                             reply_markup=back_admin_kb())
        return

    if act == "kb_label":
        if not text:
            await message.answer("Нужен текст.", reply_markup=cancel_kb())
            return
        lay = get_layout(p["name"])
        lay["buttons"][p["bid"]]["label"] = text[:64]
        save_layout(p["name"], lay)
        pend_clear()
        await message.answer("✅ Название сохранено.", reply_markup=back_admin_kb())
        return

    if act == "kb_move":
        lay = get_layout(p["name"])
        if not text.isdigit() or not (1 <= int(text) <= len(lay["rows"]) + 1):
            await message.answer(f"Отправь номер ряда от 1 до {len(lay['rows']) + 1}.", reply_markup=cancel_kb())
            return
        move_button(lay, p["bid"], int(text))
        save_layout(p["name"], lay)
        pend_clear()
        await message.answer("✅ Кнопка перенесена.", reply_markup=back_admin_kb())
        return

    if act == "kb_action":
        if not text:
            await message.answer("Нужна ссылка или действие.", reply_markup=cancel_kb())
            return
        lay = get_layout(p["name"])
        lay["buttons"][p["bid"]]["action"] = f"url:{text}" if text.startswith("http") else text
        save_layout(p["name"], lay)
        pend_clear()
        await message.answer("✅ Действие сохранено.", reply_markup=back_admin_kb())
        return

    if act == "kb_add":
        parts = [x.strip() for x in text.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.answer("Формат: Название | https://ссылка (или действие, например m:about)",
                                 reply_markup=cancel_kb())
            return
        lay = get_layout(p["name"])
        bid = f"u{int(time.time() * 1000) % 10**9}"
        action = f"url:{parts[1]}" if parts[1].startswith("http") else parts[1]
        lay["buttons"][bid] = {"label": parts[0][:64], "action": action}
        lay["rows"].append([bid])
        save_layout(p["name"], lay)
        pend_clear()
        await message.answer("✅ Кнопка добавлена в новый ряд.", reply_markup=back_admin_kb())
        return

    if act == "projadd":
        parts = [x.strip() for x in text.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.answer("Формат: Название | ссылка", reply_markup=cancel_kb())
            return
        q("INSERT INTO projects(title, url) VALUES(?,?)", (parts[0], parts[1]))
        pend_clear()
        await message.answer("✅ Проект добавлен.", reply_markup=back_admin_kb())
        return

    if act == "vadd":
        parts = [x.strip() for x in text.split("|")]
        name, username, amount, post_url = (parts + ["", "", "", ""])[:4]
        if not name:
            await message.answer("Формат: Имя | @username | сумма | ссылка на пост", reply_markup=cancel_kb())
            return
        q("INSERT INTO vouches(kind, name, username, amount, post_url) VALUES(?,?,?,?,?)",
          (p["kind"], name, username, amount, post_url))
        pend_clear()
        await message.answer("✅ Запись добавлена.", reply_markup=back_admin_kb())
        return

    if act == "bc":
        pend_set({"action": "bc_ready", "src_chat": message.chat.id, "src_msg": message.message_id})
        await message.answer("Это сообщение будет разослано всем пользователям. Отправить?",
                             reply_markup=ikb([[("✅ Отправить", "bc:go"), ("❌ Отмена", "bc:no")]]))
        return


# ============================ Ответ админа ====================================

@router.message(F.reply_to_message, F.from_user.id == ADMIN_ID, StateFilter(None))
async def admin_reply(message: Message):
    uid = relay_user(message.reply_to_message.message_id)
    if not uid:
        await message.answer("Не нашёл, кому ответить. Ответь на сообщение пользователя.")
        return
    try:
        await forward_one(message.bot, uid, message, "💬 Ответ администратора", bold_header=True)
        await message.bot.set_message_reaction(
            chat_id=message.chat.id, message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji="👍")])
    except Exception as e:
        await message.answer(f"Не удалось отправить: {e}")


# ============================ Состояния пользователя ==========================

@router.message(StateFilter(UserSt.chat))
async def chat_msg(message: Message, state: FSMContext):
    data = await state.get_data()
    await relay(message, anonymous=data.get("anon", False))


@router.message(StateFilter(UserSt.coop))
async def coop_msg(message: Message, state: FSMContext):
    await relay(message, anonymous=False, tag=" | 🤝 Сотрудничество")
    await state.clear()
    await message.answer("✅ Отправлено! Я отвечу здесь.", reply_markup=kb_markup("nav"))


@router.callback_query(F.data == "chat:end")
async def chat_end(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_section(cb, "chat_end", menu_markup(cb.from_user.id))
    await cb.answer()


# ============================ Меню (инлайн) ====================================

@router.callback_query(F.data == "m:home")
async def go_home(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_section(cb, "menu", menu_markup(cb.from_user.id))
    await cb.answer()


@router.callback_query(F.data.startswith("m:"))
async def open_section(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    await state.clear()

    if key == "about":
        await show_section(cb, "about", kb_markup("nav"))

    elif key == "projects":
        rows = q("SELECT * FROM projects ORDER BY id", all_=True)
        pre = [[InlineKeyboardButton(text=r["title"], url=r["url"])] for r in rows]
        await show_section(cb, "projects", kb_markup("nav", pre=pre))

    elif key == "coop":
        await state.set_state(UserSt.coop)
        await show_section(cb, "cooperation", kb_markup("nav"))

    elif key == "profile":
        ensure_user(cb.from_user)
        u = q("SELECT * FROM users WHERE id=?", (cb.from_user.id,), one=True)
        text = (
            "🙋 <b>Профиль</b>\n\n"
            f"🆔 ID пользователя: <code>{u['id']}</code>\n"
            f"📅 Дата регистрации в боте: {u['created_at']}\n"
            f"💬 Количество обращений к тебе: {u['appeals']}\n"
            f"✉️ Количество отправленных сообщений: {u['sent']}"
        )
        await show_text(cb, text, kb_markup("nav"), html=True)

    elif key == "subs":
        await show_section(cb, "subs", kb_markup("subs"))

    elif key == "write":
        await show_section(cb, "write", kb_markup("write"))

    await cb.answer()


@router.callback_query(F.data.in_({"wr:norm", "wr:anon"}))
async def write_mode(cb: CallbackQuery, state: FSMContext):
    await state.set_state(UserSt.chat)
    await state.update_data(anon=(cb.data == "wr:anon"))
    await show_section(cb, "chat_start", kb_markup("chat"))
    await cb.answer()


@router.callback_query(F.data.startswith("sub:"))
async def sub_cb(cb: CallbackQuery):
    kind = cb.data.split(":", 1)[1]
    await show_text(cb, vouch_list_html(kind), kb_markup("nav", pre=vouch_post_rows(kind)), html=True)
    await cb.answer()


@router.message(F.text)
async def fallback_text(message: Message, state: FSMContext):
    await send_section(message.bot, message.chat.id, "menu", menu_markup(message.from_user.id))


# ============================ Админ-панель (кнопки) ============================

@router.callback_query(F.from_user.id == ADMIN_ID, F.data.startswith("adm:"))
async def admin_cb(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    action = parts[1]
    a = parts[2] if len(parts) > 2 else None
    b = parts[3] if len(parts) > 3 else None

    if action == "home":
        await state.clear()
        pend_clear()
        await show_text(cb, "⚙️ Админ-панель", admin_kb())

    elif action == "sections":
        t, m = sections_screen()
        await show_text(cb, t, m)

    elif action == "secm":
        t, m = section_edit_screen(a)
        await show_text(cb, t, m)

    elif action == "sec":
        pend_set({"action": "sec", "key": a})
        await show_text(cb, f"Отправь новый текст или медиа для «{SECTION_NAMES[a]}».\n"
                            "Форматирование сохранится. Эмодзи раздела не меняется.", cancel_kb())

    elif action == "icon":
        pend_set({"action": "icon", "key": a})
        await show_text(cb, f"Отправь эмодзи для «{SECTION_NAMES[a]}» (можно премиум).\n"
                            "Текст раздела не меняется. Чтобы убрать эмодзи, отправь «-».", cancel_kb())

    elif action == "iclear":
        kv_del(f"icon:{a}")
        t, m = section_edit_screen(a)
        await show_text(cb, "✅ Эмодзи убрано.\n\n" + t, m)

    elif action == "kbs":
        t, m = kbs_screen()
        await show_text(cb, t, m)

    elif action == "kb":
        t, m = layout_view(a)
        await show_text(cb, t, m)

    elif action == "bt":
        t, m = button_menu(a, b)
        await show_text(cb, t, m)

    elif action == "bl":
        pend_set({"action": "kb_label", "name": a, "bid": b})
        await show_text(cb, "Отправь новое название кнопки (обычным текстом).", cancel_kb())

    elif action == "bi":
        pend_set({"action": "bicon", "name": a, "bid": b})
        await show_text(cb, "Отправь сообщение с премиум эмодзи — оно станет иконкой кнопки.\n"
                            "Иконка видна только если у владельца бота есть Telegram Premium.",
                        cancel_kb())

    elif action == "bic":
        lay = get_layout(a)
        if b in lay["buttons"]:
            lay["buttons"][b].pop("icon", None)
            save_layout(a, lay)
        t, m = button_menu(a, b)
        await show_text(cb, "✅ Иконка убрана.\n\n" + t, m)

    elif action == "bm":
        pend_set({"action": "kb_move", "name": a, "bid": b})
        await show_text(cb, "Отправь номер ряда, куда перенести кнопку "
                            "(последний номер + 1 — новый ряд).", cancel_kb())

    elif action == "ba":
        pend_set({"action": "kb_action", "name": a, "bid": b})
        await show_text(cb, "Отправь ссылку (https://...) или действие:\n"
                            "m:about, m:projects, m:coop, m:profile, m:subs, m:write, m:home",
                        cancel_kb())

    elif action == "bd":
        lay = get_layout(a)
        lay["buttons"].pop(b, None)
        for row in lay["rows"]:
            if b in row:
                row.remove(b)
        lay["rows"] = [r for r in lay["rows"] if r]
        save_layout(a, lay)
        t, m = layout_view(a)
        await show_text(cb, "🗑 Кнопка удалена.\n\n" + t, m)

    elif action == "badd":
        pend_set({"action": "kb_add", "name": a})
        await show_text(cb, "Отправь: Название | https://ссылка (новая кнопка появится в новом ряду).",
                        cancel_kb())

    elif action == "projects":
        t, m = projects_screen()
        await show_text(cb, t, m, html=True)

    elif action == "projadd":
        pend_set({"action": "projadd"})
        await show_text(cb, "Отправь: Название | ссылка", cancel_kb())

    elif action == "projdel":
        q("DELETE FROM projects WHERE id=?", (int(a),))
        t, m = projects_screen()
        await show_text(cb, t, m, html=True)

    elif action == "vouch":
        t, m = vouch_screen(a)
        await show_text(cb, t, m, html=True)

    elif action == "vadd":
        pend_set({"action": "vadd", "kind": a})
        await show_text(cb, "Отправь: Имя | @username | сумма | ссылка на пост", cancel_kb())

    elif action == "vdel":
        row = q("SELECT kind FROM vouches WHERE id=?", (int(a),), one=True)
        q("DELETE FROM vouches WHERE id=?", (int(a),))
        t, m = vouch_screen(row["kind"] if row else "for_me")
        await show_text(cb, t, m, html=True)

    elif action == "broadcast":
        pend_set({"action": "bc"})
        await show_text(cb, "Отправь сообщение для рассылки (текст, фото, видео, форматирование, "
                            "премиум эмодзи).", cancel_kb())

    elif action == "stats":
        s = q("SELECT COUNT(*) AS c, COALESCE(SUM(sent),0) AS s, COALESCE(SUM(appeals),0) AS a FROM users",
              one=True)
        await show_text(cb, f"📊 Статистика\n\n👥 Пользователей: {s['c']}\n"
                            f"✉️ Сообщений боту: {s['s']}\n💬 Обращений к тебе: {s['a']}",
                        back_admin_kb())

    await cb.answer()


@router.callback_query(F.data == "bc:go", F.from_user.id == ADMIN_ID)
async def bc_go(cb: CallbackQuery):
    p = pend_get()
    pend_clear()
    if not p or p.get("action") != "bc_ready":
        await show_text(cb, "Нет сообщения для рассылки.", back_admin_kb())
        await cb.answer()
        return
    users = q("SELECT id FROM users", all_=True)
    ok = fail = 0
    for u in users:
        try:
            await cb.bot.copy_message(u["id"], p["src_chat"], p["src_msg"])
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await show_text(cb, f"📢 Рассылка завершена. Доставлено: {ok}, ошибок: {fail}", back_admin_kb())
    await cb.answer()


@router.callback_query(F.data == "bc:no", F.from_user.id == ADMIN_ID)
async def bc_no(cb: CallbackQuery):
    pend_clear()
    await show_text(cb, "⚙️ Админ-панель", admin_kb())
    await cb.answer()


# ============================ Инлайн-режим ====================================
# В BotFather включи инлайн-режим: /setinline
# Использование в любом чате:  @BotUser za  или  @BotUser ot

@router.inline_query()
async def inline_search(iq: InlineQuery):
    query = (iq.query or "").strip().lower()
    if query.startswith("za"):
        kinds = ["for_me"]
    elif query.startswith("ot"):
        kinds = ["by_me"]
    else:
        kinds = ["for_me", "by_me"]

    results = []
    for kind in kinds:
        for r in vouches(kind):
            kb = None
            if r["post_url"]:
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="🔗 Посмотреть пост", url=r["post_url"])]])
            results.append(InlineQueryResultArticle(
                id=f"{kind}{r['id']}",
                title=r["name"],
                description=" · ".join(x for x in [r["username"], r["amount"]] if x) or None,
                input_message_content=InputTextMessageContent(
                    message_text=f"<b>{KIND_NAMES[kind]}</b>\n\n{vouch_text(r)}",
                    parse_mode="HTML",
                ),
                reply_markup=kb,
            ))
    await iq.answer(results[:50], cache_time=5, is_personal=True)


# ================================ Запуск =====================================

async def main():
    logging.basicConfig(level=logging.INFO)
    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.middleware(Track())
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())