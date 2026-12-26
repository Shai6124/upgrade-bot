# -*- coding: utf-8 -*-
"""
Апгрейд-бот, версия 4: трейдинг + чтение, речи нет.

- Темы без дедлайнов, закрепление: теория + практика.
- У каждой темы кнопка «Обучалка» — готовая подборка видео по теме.
- Книги идут очередью: прочитал — следующая сразу.
- Слова необязательны: /word по желанию, ничего не блокируют.
- Утро: бот сам запоминает чат при любом сообщении и шлёт напоминание.

Запуск: заполни .env (см. README.md) и выполни `python bot.py`.
"""

import base64
import os
import requests
import shutil
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone

import telebot
from telebot import types

from curriculum import WEEKS, learn_url, stepik_url

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "upgrade.db")
RECORDS_DIR = os.path.join(BASE_DIR, "записи")


# ---------- настройки из .env ----------

def load_env(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env(os.path.join(BASE_DIR, ".env"))

TOKEN = os.environ.get("UPGRADE_BOT_TOKEN", "").strip()
MORNING_TIME = os.environ.get("MORNING_TIME", "08:00").strip()
TZ_OFFSET = float(os.environ.get("TZ_OFFSET", "3"))
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_REPO = os.environ.get("HF_REPO", "").strip()
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()
GH_BACKUP_REPO = os.environ.get("GH_BACKUP_REPO", "").strip()
WEB_URL = os.environ.get("WEB_URL", "").strip()

if not TOKEN:
    print("Нет токена. Создай файл .env с UPGRADE_BOT_TOKEN — инструкция в README.md")
    raise SystemExit(1)

TZ = timezone(timedelta(hours=TZ_OFFSET))
bot = telebot.TeleBot(TOKEN, parse_mode="HTML")


# ---------- база данных ----------

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute(
        """CREATE TABLE IF NOT EXISTS progress(
               chat_id INTEGER, date TEXT,
               code INTEGER DEFAULT 0, speech INTEGER DEFAULT 0, mind INTEGER DEFAULT 0,
               PRIMARY KEY(chat_id, date))"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS diary(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               chat_id INTEGER, ts TEXT, kind TEXT, text TEXT)"""
    )
    con.execute("CREATE TABLE IF NOT EXISTS chats(chat_id INTEGER PRIMARY KEY, created TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS topic(chat_id INTEGER PRIMARY KEY, idx INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS reading(chat_id INTEGER PRIMARY KEY, idx INTEGER)")
    con.execute(
        """CREATE TABLE IF NOT EXISTS sections(
               chat_id INTEGER, topic INTEGER,
               theory INTEGER DEFAULT 0, practice INTEGER DEFAULT 0,
               reading INTEGER DEFAULT 0, words INTEGER DEFAULT 0,
               PRIMARY KEY(chat_id, topic))"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS word_queue(
               chat_id INTEGER, word TEXT, meaning TEXT,
               PRIMARY KEY(chat_id, word))"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS words_done(
               chat_id INTEGER, word TEXT,
               PRIMARY KEY(chat_id, word))"""
    )
    con.commit()
    return con


def ensure_chat(chat_id):
    """Запоминаем чат для утренних напоминаний при любом сообщении."""
    con = db()
    con.execute(
        "INSERT OR IGNORE INTO chats(chat_id, created) VALUES(?,?)",
        (chat_id, datetime.now(TZ).isoformat(timespec="minutes")),
    )
    con.commit()


def get_row(chat_id, day):
    con = db()
    r = con.execute(
        "SELECT * FROM progress WHERE chat_id=? AND date=?", (chat_id, day.isoformat())
    ).fetchone()
    if r is None:
        return {"code": 0, "speech": 0, "mind": 0}
    return {"code": r["code"], "speech": r["speech"], "mind": r["mind"]}


def toggle_task(chat_id, day, task):
    row = get_row(chat_id, day)
    new = dict(row)
    new[task] = 0 if row[task] else 1
    con = db()
    con.execute(
        "INSERT OR REPLACE INTO progress(chat_id, date, code, speech, mind) VALUES(?,?,?,?,?)",
        (chat_id, day.isoformat(), new["code"], new["speech"], new["mind"]),
    )
    con.commit()
    mark_dirty()


def diary_add(chat_id, kind, text):
    con = db()
    con.execute(
        "INSERT INTO diary(chat_id, ts, kind, text) VALUES(?,?,?,?)",
        (chat_id, datetime.now(TZ).isoformat(timespec="minutes"), kind, text),
    )
    con.commit()
    mark_dirty()


def done_map(chat_id):
    con = db()
    rows = con.execute(
        "SELECT date, code+speech+mind AS total FROM progress WHERE chat_id=?", (chat_id,)
    ).fetchall()
    return {r["date"]: r["total"] > 0 for r in rows}


def streak(chat_id):
    done = done_map(chat_id)
    day = date.today()
    if not done.get(day.isoformat()):
        day -= timedelta(days=1)
    n = 0
    while done.get(day.isoformat()):
        n += 1
        day -= timedelta(days=1)
    return n


# ---------- облако: бэкапы прогресса ----------

try:
    from huggingface_hub import HfApi, hf_hub_download
except ImportError:
    HfApi = None

GH_API = "https://api.github.com"


def cloud_backend():
    if GH_TOKEN and GH_BACKUP_REPO:
        return "github"
    if HF_TOKEN and HF_REPO and HfApi is not None:
        return "hf"
    return None


def cloud_ready():
    return cloud_backend() is not None


def gh_headers():
    return {
        "Authorization": f"token {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "upgrade-bot",
    }


def gh_create_repo():
    name = GH_BACKUP_REPO.split("/")[-1]
    try:
        r = requests.post(
            f"{GH_API}/user/repos",
            headers=gh_headers(),
            json={"name": name, "private": True, "description": "Бэкапы бота «Апгрейд»"},
            timeout=30,
        )
        if r.status_code not in (201, 422):
            print("github: репозиторий не создан:", r.status_code, r.text[:200])
    except Exception as e:
        print("github repo create failed:", e)


def gh_upload_file(local_path, repo_path):
    with open(local_path, "rb") as f:
        content = base64.b64encode(f.read()).decode()
    url = f"{GH_API}/repos/{GH_BACKUP_REPO}/contents/{repo_path}"
    r = requests.get(url, headers=gh_headers(), timeout=30)
    body = {"message": f"backup: {repo_path}", "content": content}
    if r.status_code == 200:
        body["sha"] = r.json().get("sha")
    r = requests.put(url, headers=gh_headers(), json=body, timeout=60)
    r.raise_for_status()


def gh_restore_db():
    r = requests.get(
        f"{GH_API}/repos/{GH_BACKUP_REPO}/contents/upgrade.db", headers=gh_headers(), timeout=30
    )
    if r.status_code != 200:
        return
    with open(DB_PATH, "wb") as f:
        f.write(base64.b64decode(r.json()["content"]))
    print("база восстановлена из GitHub")


def cloud_init():
    if cloud_backend() == "github":
        gh_create_repo()
    elif cloud_backend() == "hf":
        try:
            HfApi(token=HF_TOKEN).create_repo(HF_REPO, repo_type="dataset", private=True, exist_ok=True)
        except Exception as e:
            print("cloud init failed:", e)


def cloud_restore():
    if os.path.exists(DB_PATH):
        return
    backend = cloud_backend()
    if backend == "github":
        try:
            gh_restore_db()
        except Exception as e:
            print("restore failed:", e)
    elif backend == "hf":
        try:
            src = hf_hub_download(repo_id=HF_REPO, filename="upgrade.db", repo_type="dataset", token=HF_TOKEN)
            shutil.copy(src, DB_PATH)
            print("база восстановлена из облака")
        except Exception:
            pass


def cloud_upload_db():
    if cloud_backend() == "github":
        gh_upload_file(DB_PATH, "upgrade.db")
    elif cloud_backend() == "hf":
        HfApi(token=HF_TOKEN).upload_file(
            path_or_fileobj=DB_PATH,
            path_in_repo="upgrade.db",
            repo_id=HF_REPO,
            repo_type="dataset",
        )


def cloud_upload_voice(filepath, name):
    if cloud_backend() == "github":
        try:
            gh_upload_file(filepath, f"records/{name}")
        except Exception as e:
            print("voice upload failed:", e)
    elif cloud_backend() == "hf":
        try:
            HfApi(token=HF_TOKEN).upload_file(
                path_or_fileobj=filepath,
                path_in_repo=f"records/{name}",
                repo_id=HF_REPO,
                repo_type="dataset",
            )
        except Exception as e:
            print("voice upload failed:", e)


_dirty = threading.Event()


def mark_dirty():
    _dirty.set()


def backup_loop():
    if not cloud_ready():
        return
    last = 0.0
    while True:
        time.sleep(60)
        now = time.time()
        if not _dirty.is_set() and now - last < 86400:
            continue
        try:
            cloud_upload_db()
            _dirty.clear()
            last = now
        except Exception as e:
            print("backup failed:", e)


# ---------- темы (дедлайнов нет) ----------

def current_topic(chat_id):
    con = db()
    r = con.execute("SELECT idx FROM topic WHERE chat_id=?", (chat_id,)).fetchone()
    if r is None:
        return 1
    return max(1, min(r["idx"], len(WEEKS)))


def set_topic(chat_id, idx):
    con = db()
    con.execute("INSERT OR REPLACE INTO topic(chat_id, idx) VALUES(?,?)", (chat_id, idx))
    con.commit()
    mark_dirty()


def get_sections(chat_id, topic):
    con = db()
    r = con.execute(
        "SELECT * FROM sections WHERE chat_id=? AND topic=?", (chat_id, topic)
    ).fetchone()
    base = {"theory": 0, "practice": 0, "reading": 0, "words": 0}
    if r is None:
        return base
    for key in base:
        base[key] = r[key]
    return base


def toggle_section(chat_id, topic, key):
    cur = get_sections(chat_id, topic)
    new = dict(cur)
    new[key] = 0 if cur[key] else 1
    con = db()
    con.execute(
        """INSERT OR REPLACE INTO sections(chat_id, topic, theory, practice, reading, words)
           VALUES(?,?,?,?,?,?)""",
        (chat_id, topic, new["theory"], new["practice"], new["reading"], new["words"]),
    )
    con.commit()
    mark_dirty()
    return new


# ---------- очередь книг ----------

def current_reading(chat_id):
    con = db()
    r = con.execute("SELECT idx FROM reading WHERE chat_id=?", (chat_id,)).fetchone()
    if r is None:
        return 1
    return max(1, min(r["idx"], len(WEEKS)))


def advance_reading(chat_id):
    idx = min(len(WEEKS), current_reading(chat_id) + 1)
    con = db()
    con.execute("INSERT OR REPLACE INTO reading(chat_id, idx) VALUES(?,?)", (chat_id, idx))
    con.commit()
    mark_dirty()
    return idx


# ---------- слова: необязательная кнопка ----------

def ensure_words(chat_id):
    topic = current_topic(chat_id)
    con = db()
    for word, meaning in WEEKS[topic].get("words", []):
        done = con.execute(
            "SELECT 1 FROM words_done WHERE chat_id=? AND word=?", (chat_id, word)
        ).fetchone()
        in_queue = con.execute(
            "SELECT 1 FROM word_queue WHERE chat_id=? AND word=?", (chat_id, word)
        ).fetchone()
        if not done and not in_queue:
            con.execute(
                "INSERT INTO word_queue(chat_id, word, meaning) VALUES(?,?,?)",
                (chat_id, word, meaning),
            )
    con.commit()


def first_pending(chat_id):
    ensure_words(chat_id)
    con = db()
    r = con.execute(
        "SELECT word, meaning FROM word_queue WHERE chat_id=? ORDER BY rowid LIMIT 1", (chat_id,)
    ).fetchone()
    if r is None:
        return None
    return r["word"], r["meaning"]


def word_learned(chat_id, word):
    con = db()
    con.execute("DELETE FROM word_queue WHERE chat_id=? AND word=?", (chat_id, word))
    con.execute("INSERT OR IGNORE INTO words_done(chat_id, word) VALUES(?,?)", (chat_id, word))
    con.commit()
    mark_dirty()


def word_retry(chat_id, word):
    con = db()
    row = con.execute(
        "SELECT meaning FROM word_queue WHERE chat_id=? AND word=?", (chat_id, word)
    ).fetchone()
    if row is None:
        return
    con.execute("DELETE FROM word_queue WHERE chat_id=? AND word=?", (chat_id, word))
    con.execute(
        "INSERT INTO word_queue(chat_id, word, meaning) VALUES(?,?,?)", (chat_id, word, row["meaning"])
    )
    con.commit()
    mark_dirty()


# ---------- тексты ----------

def fmt_today(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    rwk = WEEKS[current_reading(chat_id)]
    lines = [
        f"<b>📈 Тема {topic} из {len(WEEKS)} — {wk['theme']}</b>",
        "",
        "<b>📈 Трейдинг (30 мин)</b>",
        wk["task"],
        f"Цель: {wk['task_result']}",
        "Обучалка и разделы темы: /topic",
        "",
        "<b>📖 Чтение (15–20 мин, своим темпом)</b>",
        f"Сейчас: {rwk['read']}",
    ]
    if rwk.get("watch"):
        lines.append(f"По желанию: {rwk['watch']}")
    return "\n".join(lines)


def fmt_topic(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    sec = get_sections(chat_id, topic)
    rwk = WEEKS[current_reading(chat_id)]
    lines = [
        f"<b>Тема {topic} из {len(WEEKS)} — {wk['theme']}</b>",
        "",
        f"📈 Теория: {wk['task']}",
        f"Цель: {wk['task_result']}",
        "💰 Практика: сделки по теме на виртуальном счёте",
        f"📖 Читаю сейчас: {rwk['read']}",
    ]
    if rwk.get("watch"):
        lines.append(f"🎬 По желанию: {rwk['watch']}")
    lines += [
        "",
        'База знаний: <a href="https://academy.binance.com/ru">Binance Academy</a> — бесплатно, статьи и курсы',
        "",
        "Закрепление: теория ✅ + практика ✅ — и /next",
    ]
    if sec["theory"] and sec["practice"]:
        lines.append("📌 Тема закреплена! Открывай следующую: /next")
    return "\n".join(lines)


def fmt_report(chat_id):
    con = db()
    diary_n = con.execute(
        "SELECT COUNT(*) AS n FROM diary WHERE chat_id=?", (chat_id,)
    ).fetchone()["n"]
    topic = current_topic(chat_id)
    sec = get_sections(chat_id, topic)
    lines = [
        "<b>📊 Прогресс</b>",
        f"🔥 Серия: {streak(chat_id)} дн. подряд",
        f"Тема: {topic} из {len(WEEKS)}",
        f"Книга: {current_reading(chat_id)} из {len(WEEKS)}",
        f"Записей в дневнике: {diary_n}",
    ]
    if sec["theory"] and sec["practice"]:
        lines.append("📌 Тема закреплена — пора за /next")
    return "\n".join(lines)


HELP = (
    "Привет! Я бот программы «Апгрейд».\n\n"
    "/today — задание дня\n"
    "/topic — тема, разделы и кнопка «Обучалка»\n"
    "/next — закрепить тему и открыть следующую\n"
    "/done — отметить выполненное за день\n"
    "/report — серия и статистика\n"
    "/word — слово по желанию (необязательно)\n"
    "/words — все слова темы\n"
    "/diary записать — строка в дневник\n\n"
    "Дедлайнов нет. Тема закрыта, когда теория и практика ✅."
)


# ---------- клавиатуры ----------

def done_markup(chat_id):
    row = get_row(chat_id, date.today())
    kb = types.InlineKeyboardMarkup(row_width=1)
    for task, emoji, label in (
        ("code", "📈", "Трейдинг"),
        ("mind", "📚", "Чтение"),
    ):
        mark = "✅" if row[task] else "⬜"
        kb.add(types.InlineKeyboardButton(text=f"{mark} {emoji} {label}", callback_data=f"toggle:{task}"))
    return kb


def sections_markup(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    sec = get_sections(chat_id, topic)
    kb = types.InlineKeyboardMarkup(row_width=1)
    for key, label in (("theory", "📈 Теория"), ("practice", "💰 Виртуальные сделки")):
        mark = "✅" if sec[key] else "⬜"
        kb.add(types.InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"sec:{key}"))
    kb.add(
        types.InlineKeyboardButton(text="🎥 Видео по теме", url=learn_url(wk)),
        types.InlineKeyboardButton(text="📝 Курсы с тестами", url=stepik_url(wk)),
        types.InlineKeyboardButton(text="📖 Прочитано — следующая книга", callback_data="read:done"),
    )
    return kb


def word_markup():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("✅ Использовал", callback_data="wq:ok"),
        types.InlineKeyboardButton("🔁 Не даётся", callback_data="wq:retry"),
    )
    return kb


@bot.callback_query_handler(func=lambda c: c.data.startswith("toggle:"))
def on_toggle(call):
    task = call.data.split(":")[1]
    chat_id = call.message.chat.id
    before = get_row(chat_id, date.today())
    toggle_task(chat_id, date.today(), task)
    after = get_row(chat_id, date.today())
    bot.answer_callback_query(call.id, "Записал." if after[task] else "Убрал отметку.")
    bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=done_markup(chat_id))
    if after["code"] and after["mind"] and not (before["code"] and before["mind"]):
        bot.send_message(chat_id, f"🔥 День закрыт! Серия: {streak(chat_id)} дн. подряд.")


@bot.callback_query_handler(func=lambda c: c.data.startswith("sec:"))
def on_section(call):
    key = call.data.split(":")[1]
    chat_id = call.message.chat.id
    topic = current_topic(chat_id)
    before = get_sections(chat_id, topic)
    after = toggle_section(chat_id, topic, key)
    bot.answer_callback_query(call.id, "Закреплено." if after[key] else "Снял отметку.")
    bot.edit_message_text(
        fmt_topic(chat_id), chat_id, call.message.message_id, reply_markup=sections_markup(chat_id)
    )
    if after["theory"] and after["practice"] and not (before["theory"] and before["practice"]):
        bot.send_message(
            chat_id,
            f"📌 Тема «{WEEKS[topic]['theme']}» закреплена! Открывай следующую: /next",
        )


@bot.callback_query_handler(func=lambda c: c.data == "read:done")
def on_read(call):
    chat_id = call.message.chat.id
    if current_reading(chat_id) >= len(WEEKS):
        bot.answer_callback_query(call.id, "Вся программа прочитана!")
        bot.edit_message_text(
            "📖 Это была последняя книга программы — дальше читай что душе угодно!",
            chat_id, call.message.message_id,
        )
        return
    idx = advance_reading(chat_id)
    rwk = WEEKS[idx]
    bot.answer_callback_query(call.id, "Прочитано!")
    text = f"📖 Прочитано! Следующая книга:\n\n<b>{rwk['read']}</b>"
    if rwk.get("watch"):
        text += f"\n🎬 По желанию: {rwk['watch']}"
    bot.edit_message_text(text, chat_id, call.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("wq:"))
def on_word(call):
    action = call.data.split(":")[1]
    chat_id = call.message.chat.id
    first = first_pending(chat_id)
    if first is None:
        bot.answer_callback_query(call.id, "Очередь пуста")
        bot.edit_message_text("🔤 Все слова заучены — красавчик!", chat_id, call.message.message_id)
        return
    word, meaning = first
    if action == "ok":
        word_learned(chat_id, word)
        nxt = first_pending(chat_id)
        bot.answer_callback_query(call.id, f"«{word}» — в актив!")
        if nxt is None:
            bot.edit_message_text(f"✅ «{word}» — в актив. Очередь пуста!", chat_id, call.message.message_id)
            return
        nw, nm = nxt
        bot.edit_message_text(
            f"✅ «{word}» — в актив!\n\nСледующее: <b>{nw}</b> — {nm}.",
            chat_id, call.message.message_id, reply_markup=word_markup(),
        )
    else:
        word_retry(chat_id, word)
        nxt = first_pending(chat_id)
        bot.answer_callback_query(call.id, "Вернёмся позже")
        if nxt is None:
            bot.edit_message_text(f"🔁 «{word}» вернётся позже.", chat_id, call.message.message_id)
            return
        nw, nm = nxt
        bot.edit_message_text(
            f"🔁 «{word}» вернётся позже.\n\nСледующее: <b>{nw}</b> — {nm}.",
            chat_id, call.message.message_id, reply_markup=word_markup(),
        )


# ---------- команды ----------

@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    ensure_chat(message.chat.id)
    bot.reply_to(message, HELP)


@bot.message_handler(commands=["today"])
def cmd_today(message):
    ensure_chat(message.chat.id)
    bot.send_message(
        message.chat.id, fmt_today(message.chat.id), reply_markup=done_markup(message.chat.id)
    )


@bot.message_handler(commands=["done"])
def cmd_done(message):
    ensure_chat(message.chat.id)
    bot.send_message(message.chat.id, "Что уже сделано сегодня?", reply_markup=done_markup(message.chat.id))


@bot.message_handler(commands=["topic", "week"])
def cmd_topic(message):
    ensure_chat(message.chat.id)
    bot.send_message(
        message.chat.id, fmt_topic(message.chat.id), reply_markup=sections_markup(message.chat.id)
    )


@bot.message_handler(commands=["next"])
def cmd_next(message):
    chat_id = message.chat.id
    ensure_chat(chat_id)
    topic = current_topic(chat_id)
    sec = get_sections(chat_id, topic)
    missing = []
    if not sec["theory"]:
        missing.append("📈 Теория")
    if not sec["practice"]:
        missing.append("💰 Виртуальные сделки")
    force = "force" in (message.text or "").lower()
    if missing and not force:
        bot.reply_to(
            message,
            "Тема ещё не закреплена, осталось:\n• " + "\n• ".join(missing)
            + "\n\nОтметь в /topic — или отправь /next force, если решил двигаться.",
        )
        return
    if topic >= len(WEEKS):
        bot.reply_to(message, "Это была последняя тема — экзамен сдан! Время второго сезона 🙂")
        return
    set_topic(chat_id, topic + 1)
    bot.send_message(
        chat_id,
        f"✅ Тема «{WEEKS[topic]['theme']}» закрыта. Новая тема:\n\n{fmt_topic(chat_id)}",
        reply_markup=sections_markup(chat_id),
    )


@bot.message_handler(commands=["words"])
def cmd_words(message):
    ensure_chat(message.chat.id)
    topic = current_topic(message.chat.id)
    words = WEEKS[topic].get("words", [])
    if not words:
        bot.reply_to(message, "В этой теме слов нет.")
        return
    text = "<b>Слова темы (необязательно):</b>\n" + "\n".join(f"• {w} — {m}" for w, m in words)
    text += "\n\nЗаучивать по желанию: /word"
    bot.reply_to(message, text)


@bot.message_handler(commands=["word"])
def cmd_word(message):
    ensure_chat(message.chat.id)
    first = first_pending(message.chat.id)
    if first is None:
        bot.reply_to(message, "🔤 Все слова заучены. Это необязательный раздел — молодец, что вообще зашёл!")
        return
    word, meaning = first
    bot.send_message(
        message.chat.id,
        f"🔤 Слово: <b>{word}</b> — {meaning}.\nНеобязательно: используешь — жми, не даётся — вернётся.",
        reply_markup=word_markup(),
    )


@bot.message_handler(commands=["report"])
def cmd_report(message):
    ensure_chat(message.chat.id)
    bot.reply_to(message, fmt_report(message.chat.id))


@bot.message_handler(commands=["diary"])
def cmd_diary(message):
    ensure_chat(message.chat.id)
    parts = (message.text or "").split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not rest:
        bot.reply_to(message, "Пример: /diary рынок стоял раком, но чек-лист я не нарушил")
        return
    diary_add(message.chat.id, "запись", rest)
    bot.reply_to(message, "📓 Записал.")


# ---------- голосовые: просто в архив ----------

@bot.message_handler(content_types=["voice"])
def on_voice(message):
    ensure_chat(message.chat.id)
    try:
        info = bot.get_file(message.voice.file_id)
        data = bot.download_file(info.file_path)
        os.makedirs(RECORDS_DIR, exist_ok=True)
        name = datetime.now(TZ).strftime("%Y-%m-%d_%H%M.ogg")
        with open(os.path.join(RECORDS_DIR, name), "wb") as f:
            f.write(data)
        diary_add(message.chat.id, "голос", name)
        cloud_upload_voice(os.path.join(RECORDS_DIR, name), name)
        bot.reply_to(message, f"🎙 Записал в архив: {name}")
    except Exception as e:
        bot.reply_to(message, f"Не получилось сохранить запись: {e}")


# ---------- всё остальное ----------

@bot.message_handler(func=lambda m: True, content_types=["text"])
def any_text(message):
    ensure_chat(message.chat.id)
    bot.reply_to(message, "Команды: /today, /topic, /next — или нажми кнопку «/» слева от поля ввода")


# ---------- утреннее напоминание ----------

def all_chats():
    con = db()
    return [r["chat_id"] for r in con.execute("SELECT chat_id FROM chats").fetchall()]


def morning_msg(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    return f"☀️ Тема {topic}: {wk['theme']}. Задания дня: /today"


def morning_loop():
    sent = None
    while True:
        time.sleep(30)
        try:
            now = datetime.now(TZ)
            if now.strftime("%H:%M") == MORNING_TIME and now.date() != sent:
                sent = now.date()
                for chat_id in all_chats():
                    try:
                        bot.send_message(chat_id, morning_msg(chat_id))
                    except Exception:
                        pass
        except Exception:
            pass


# ---------- меню команд ----------

def setup_commands():
    try:
        bot.set_my_commands(
            [
                types.BotCommand("today", "задание дня"),
                types.BotCommand("topic", "тема и кнопка Обучалка"),
                types.BotCommand("next", "закрепить тему, открыть следующую"),
                types.BotCommand("done", "отметить выполненное за день"),
                types.BotCommand("report", "серия и статистика"),
                types.BotCommand("word", "слово по желанию"),
                types.BotCommand("words", "все слова темы"),
                types.BotCommand("diary", "записать в дневник"),
                types.BotCommand("help", "все команды"),
            ]
        )
    except Exception as e:
        print("set_my_commands failed:", e)


# ---------- веб-порт и самопинг ----------

def web_loop():
    port = int(os.environ.get("PORT", "7860"))

    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"upgrade bot is running")

        def log_message(self, *args):
            pass

    try:
        HTTPServer(("0.0.0.0", port), Handler).serve_forever()
    except OSError as e:
        print(f"порт {port} не поднялся (не критично): {e}")


def keepalive_loop():
    while True:
        time.sleep(600)
        try:
            requests.get(WEB_URL, timeout=30)
        except Exception as e:
            print("keepalive failed:", e)


if __name__ == "__main__":
    cloud_init()
    cloud_restore()
    setup_commands()
    threading.Thread(target=web_loop, daemon=True).start()
    threading.Thread(target=morning_loop, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    if WEB_URL:
        threading.Thread(target=keepalive_loop, daemon=True).start()
        print("keepalive on:", WEB_URL)
    print("Bot is running. Press Ctrl+C to stop.")
    while True:
        try:
            bot.infinity_polling(skip_pending=True)
        except Exception as e:
            print("polling упал, пробую снова через минуту:", e)
            time.sleep(60)
