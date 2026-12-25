# -*- coding: utf-8 -*-
"""
Апгрейд-бот, версия 3.1: трейдинг без дедлайнов, темы с разделами,
очередь книг и вдалбливание слов.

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

from curriculum import CHALLENGES, DAILY_SPEECH, MONOLOGUE_QUESTIONS, WEEKS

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
START_DATE = os.environ.get("START_DATE", "2026-12-21").strip()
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


def week_counts(chat_id):
    monday = date.today() - timedelta(days=date.today().weekday())
    con = db()
    rows = con.execute(
        "SELECT code, speech, mind FROM progress WHERE chat_id=? AND date>=?",
        (chat_id, monday.isoformat()),
    ).fetchall()
    return {
        "code": sum(r["code"] for r in rows),
        "speech": sum(r["speech"] for r in rows),
        "mind": sum(r["mind"] for r in rows),
    }


# ---------- облако: бэкапы прогресса ----------
# Бэкенд выбирается по переменным окружения:
#   GitHub: GH_TOKEN + GH_BACKUP_REPO (если пользуешься GitHub)
#   Hugging Face: HF_TOKEN + HF_REPO
# Без бэкендов бот тоже работает, но диск Render стирается при перезапуске.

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
        # 201 — создан, 422 — уже существует: оба варианта нас устраивают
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
        body["sha"] = r.json().get("sha")  # файл уже есть — обновляем, а не создаём дубль
    r = requests.put(url, headers=gh_headers(), json=body, timeout=60)
    r.raise_for_status()


def gh_restore_db():
    r = requests.get(
        f"{GH_API}/repos/{GH_BACKUP_REPO}/contents/upgrade.db", headers=gh_headers(), timeout=30
    )
    if r.status_code != 200:
        return  # бэкапа ещё нет — обычный первый запуск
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
    """Поднимает базу из облака на чистой машине: после редеплоя или переустановки."""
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
            pass  # в облаке ещё нет базы — обычный первый запуск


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
    """Копит изменения и бэкапит базу в облако: скоро после правок и раз в сутки."""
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
    ensure_words(chat_id)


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


def challenge_of(chat_id):
    return CHALLENGES.get(min(6, (current_topic(chat_id) - 1) // 4 + 1))


def day_question():
    start = date.fromisoformat(START_DATE)
    idx = max(0, (date.today() - start).days)
    return MONOLOGUE_QUESTIONS[idx % len(MONOLOGUE_QUESTIONS)]


# ---------- очередь книг: прочитал — сразу следующая ----------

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


# ---------- очередь слов: вдалбливаем, пока не используешь ----------

def ensure_words(chat_id):
    """Слова текущей темы стоят в очереди, пока не помечены выученными."""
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


def pending_words(chat_id):
    """Сколько слов текущей темы ещё не заучено."""
    ensure_words(chat_id)
    topic = current_topic(chat_id)
    topic_list = [w for w, _ in WEEKS[topic].get("words", [])]
    con = db()
    rows = con.execute("SELECT word FROM word_queue WHERE chat_id=?", (chat_id,)).fetchall()
    pending = {r["word"] for r in rows}
    left = [w for w in topic_list if w in pending]
    return left, len(rows)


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
        "",
        "<b>🎤 Речь (10 мин)</b>",
        DAILY_SPEECH[date.today().weekday()],
        "",
        "<b>📖 Чтение (15–20 мин, своим темпом)</b>",
        f"Сейчас: {rwk['read']}",
    ]
    if rwk.get("watch"):
        lines.append(f"По желанию: {rwk['watch']}")
    lines += [
        "",
        f"🎙 Вопрос для монолога: {day_question()}",
        "",
        "Разделы темы: /topic • Слово для заучивания: /word",
    ]
    return "\n".join(lines)


def fmt_topic(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    sec = get_sections(chat_id, topic)
    left_words, queue_len = pending_words(chat_id)
    rwk = WEEKS[current_reading(chat_id)]
    lines = [
        f"<b>Тема {topic} из {len(WEEKS)} — {wk['theme']}</b>",
        "",
        f"📈 Теория: {wk['task']}",
        f"Цель: {wk['task_result']}",
        "💰 Практика: сделки по теме на виртуальном счёте",
        f"📖 Читаю сейчас: {rwk['read']}",
        f"🔤 Слова: {len(left_words)} из 5 темы ещё в работе (/word)",
        f"🎤 Навык речи: {wk['speech']}",
    ]
    if rwk.get("watch"):
        lines.append(f"🎬 По желанию: {rwk['watch']}")
    if wk.get("story"):
        lines.append(f"💡 История для разговора: {wk['story']}")
    done_count = (1 if sec["theory"] else 0) + (1 if sec["practice"] else 0) + (0 if left_words else 1)
    lines += ["", f"Закреплено: {done_count} из 3 (теория, практика, слова)"]
    if done_count == 3:
        lines.append("📌 Тема закреплена! Открывай следующую: /next")
    else:
        lines.append("Теорию и практику отмечай кнопками ниже. Слова закроются сами — через /word.")
    return "\n".join(lines)


def fmt_report(chat_id):
    counts = week_counts(chat_id)
    total = sum(done_map(chat_id).values())
    con = db()
    diary_n = con.execute(
        "SELECT COUNT(*) AS n FROM diary WHERE chat_id=?", (chat_id,)
    ).fetchone()["n"]
    topic = current_topic(chat_id)
    sec = get_sections(chat_id, topic)
    left_words, queue_len = pending_words(chat_id)
    done_sections = (1 if sec["theory"] else 0) + (1 if sec["practice"] else 0) + (0 if left_words else 1)
    lines = [
        "<b>📊 Прогресс</b>",
        f"🔥 Серия: {streak(chat_id)} дн. подряд",
        f"Тема: {topic} из {len(WEEKS)}, закреплено {done_sections}/3",
        f"Книга: {current_reading(chat_id)} из {len(WEEKS)}",
        f"Слов в очереди на заучивание: {queue_len}",
        f"На этой неделе: трейдинг {counts['code']}, речь {counts['speech']}, кругозор {counts['mind']}",
        f"Всего дней с занятиями: {total}",
        f"Записей в дневнике: {diary_n}",
    ]
    challenge = challenge_of(chat_id)
    if challenge:
        lines += ["", f"🏆 Испытание блока: {challenge}"]
    return "\n".join(lines)


HELP = (
    "Привет! Я бот программы «Апгрейд».\n\n"
    "/today — задание дня\n"
    "/topic — текущая тема, разделы и книга\n"
    "/next — закрепить тему и открыть следующую\n"
    "/word — слово для заучивания: используй и отметь кнопкой\n"
    "/words — все слова темы\n"
    "/done — отметить выполненное за день\n"
    "/question — тема для монолога\n"
    "/story — факт для разговора\n"
    "/report — серия дней, тема, книги, слова\n"
    "/month — испытание текущего блока\n"
    "/diary записать — строка в дневник (или просто пришли голосовое)\n\n"
    "Дедлайнов нет. Книги идут очередью: прочитал — следующая сразу. "
    "Слова вдалбливаются: не смог использовать — вернутся снова. "
    "Правило одно: не пропускать два дня подряд."
)


# ---------- клавиатуры ----------

def done_markup(chat_id):
    row = get_row(chat_id, date.today())
    kb = types.InlineKeyboardMarkup(row_width=1)
    for task, emoji, label in (
        ("code", "📈", "Трейдинг"),
        ("speech", "🎤", "Речь"),
        ("mind", "📚", "Кругозор"),
    ):
        mark = "✅" if row[task] else "⬜"
        kb.add(types.InlineKeyboardButton(text=f"{mark} {emoji} {label}", callback_data=f"toggle:{task}"))
    return kb


def sections_markup(chat_id):
    topic = current_topic(chat_id)
    sec = get_sections(chat_id, topic)
    kb = types.InlineKeyboardMarkup(row_width=1)
    for key, label in (("theory", "📈 Теория"), ("practice", "💰 Виртуальные сделки")):
        mark = "✅" if sec[key] else "⬜"
        kb.add(types.InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"sec:{key}"))
    kb.add(types.InlineKeyboardButton(text="📖 Прочитано — следующая книга", callback_data="read:done"))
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
    if all(after.values()) and not all(before.values()):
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
    left_words, _ = pending_words(chat_id)
    was_done = before["theory"] and before["practice"] and not left_words
    now_done = after["theory"] and after["practice"] and not left_words
    if now_done and not was_done:
        bot.send_message(
            chat_id,
            f"📌 Тема «{WEEKS[topic]['theme']}» закреплена! "
            "Практика на виртуальном счёте подтверждена — открывай следующую: /next",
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
    bot.send_message(
        chat_id,
        "📖 Книга отмечена. Продолжай в своём темпе — отметишь следующую в /topic.",
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("wq:"))
def on_word(call):
    action = call.data.split(":")[1]
    chat_id = call.message.chat.id
    first = first_pending(chat_id)
    if first is None:
        bot.answer_callback_query(call.id, "Очередь пуста")
        bot.edit_message_text("🔤 Все слова темы заучены — красавчик!", chat_id, call.message.message_id)
        return
    word, meaning = first
    nxt = None
    if action == "ok":
        word_learned(chat_id, word)
        nxt = first_pending(chat_id)
        bot.answer_callback_query(call.id, f"«{word}» — в актив!")
        if nxt is None:
            bot.edit_message_text(
                f"✅ «{word}» — в актив.\n\n🔤 Все слова темы заучены! Раздел «Слова» закрыт.",
                chat_id, call.message.message_id,
            )
            return
        nw, nm = nxt
        bot.edit_message_text(
            f"✅ «{word}» — в актив!\n\nСледующее слово: <b>{nw}</b> — {nm}.\n"
            "Используй его — потом жми кнопку.",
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
            f"🔁 «{word}» не сдалось — уходит в конец очереди и вернётся. Вдалбливаем до победы.\n\n"
            f"Следующее слово: <b>{nw}</b> — {nm}.",
            chat_id, call.message.message_id, reply_markup=word_markup(),
        )


# ---------- команды ----------

@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    con = db()
    con.execute(
        "INSERT OR IGNORE INTO chats(chat_id, created) VALUES(?,?)",
        (message.chat.id, datetime.now(TZ).isoformat()),
    )
    con.commit()
    bot.reply_to(message, HELP)


@bot.message_handler(commands=["today"])
def cmd_today(message):
    bot.send_message(
        message.chat.id, fmt_today(message.chat.id), reply_markup=done_markup(message.chat.id)
    )


@bot.message_handler(commands=["done"])
def cmd_done(message):
    bot.send_message(message.chat.id, "Что уже сделано сегодня?", reply_markup=done_markup(message.chat.id))


@bot.message_handler(commands=["topic", "week"])
def cmd_topic(message):
    bot.send_message(
        message.chat.id, fmt_topic(message.chat.id), reply_markup=sections_markup(message.chat.id)
    )


@bot.message_handler(commands=["next"])
def cmd_next(message):
    chat_id = message.chat.id
    topic = current_topic(chat_id)
    sec = get_sections(chat_id, topic)
    left_words, _ = pending_words(chat_id)
    missing = []
    if not sec["theory"]:
        missing.append("📈 Теория")
    if not sec["practice"]:
        missing.append("💰 Виртуальные сделки")
    if left_words:
        missing.append("🔤 слова: " + ", ".join(left_words))
    force = "force" in (message.text or "").lower()
    if missing and not force:
        bot.reply_to(
            message,
            "Тема ещё не закреплена, осталось:\n• " + "\n• ".join(missing)
            + "\n\nОтметь теорию и практику в /topic, слова заучь через /word — "
            "или отправь /next force, если решил двигаться.",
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
    topic = current_topic(message.chat.id)
    words = WEEKS[topic].get("words", [])
    if not words:
        bot.reply_to(message, "В этой теме слов нет.")
        return
    text = "<b>Слова темы:</b>\n" + "\n".join(f"• {word} — {meaning}" for word, meaning in words)
    text += "\n\nЗаучивай через /word: использовал — кнопка, не даётся — вернётся позже."
    bot.reply_to(message, text)


@bot.message_handler(commands=["word"])
def cmd_word(message):
    first = first_pending(message.chat.id)
    if first is None:
        bot.reply_to(message, "🔤 Все слова темы заучены! Раздел «Слова» закрыт.")
        return
    word, meaning = first
    bot.send_message(
        message.chat.id,
        f"🔤 Слово: <b>{word}</b> — {meaning}.\n"
        "Используй его сегодня вживую или в монологе — потом жми кнопку.",
        reply_markup=word_markup(),
    )


@bot.message_handler(commands=["story"])
def cmd_story(message):
    story = WEEKS[current_topic(message.chat.id)].get("story") or "—"
    bot.reply_to(message, f"💡 {story}")


@bot.message_handler(commands=["question"])
def cmd_question(message):
    bot.reply_to(message, f"🎙 {day_question()}")


@bot.message_handler(commands=["month"])
def cmd_month(message):
    challenge = challenge_of(message.chat.id)
    if challenge:
        bot.reply_to(message, f"🏆 Испытание блока: {challenge}")
    else:
        bot.reply_to(message, "Испытание появится, когда начнёшь первую тему: /topic")


@bot.message_handler(commands=["report"])
def cmd_report(message):
    bot.reply_to(message, fmt_report(message.chat.id))


@bot.message_handler(commands=["diary"])
def cmd_diary(message):
    parts = (message.text or "").split(maxsplit=1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not rest:
        bot.reply_to(message, "Пример: /diary сегодня рынок стоял раком, но чек-лист я не нарушил")
        return
    diary_add(message.chat.id, "запись", rest)
    bot.reply_to(message, "📓 Записал.")


# ---------- голосовые сообщения ----------

@bot.message_handler(content_types=["voice"])
def on_voice(message):
    try:
        info = bot.get_file(message.voice.file_id)
        data = bot.download_file(info.file_path)
        os.makedirs(RECORDS_DIR, exist_ok=True)
        name = datetime.now(TZ).strftime("%Y-%m-%d_%H%M.ogg")
        with open(os.path.join(RECORDS_DIR, name), "wb") as f:
            f.write(data)
        if not get_row(message.chat.id, date.today())["speech"]:
            toggle_task(message.chat.id, date.today(), "speech")
        diary_add(message.chat.id, "голос", name)
        cloud_upload_voice(os.path.join(RECORDS_DIR, name), name)
        bot.reply_to(message, f"🎙 Записал: {name}. Речь на сегодня засчитана.")
    except Exception as e:
        bot.reply_to(message, f"Не получилось сохранить запись: {e}")


# ---------- всё остальное ----------

@bot.message_handler(func=lambda m: True, content_types=["text"])
def any_text(message):
    bot.reply_to(message, "Команды: /today, /topic, /word, /next — или нажми кнопку «/» слева от поля ввода")


# ---------- утреннее напоминание ----------

def all_chats():
    con = db()
    return [r["chat_id"] for r in con.execute("SELECT chat_id FROM chats").fetchall()]


def morning_msg(chat_id):
    topic = current_topic(chat_id)
    wk = WEEKS[topic]
    lines = [f"☀️ Доброе утро. Тема {topic}: {wk['theme']}."]
    first = first_pending(chat_id)
    if first:
        word, meaning = first
        lines.append(f"Слово дня: {word} — {meaning}.\nИспользуй и отметь кнопкой ниже.")
    else:
        lines.append("Все слова темы заучены — красавчик!")
    lines.append("Задания дня: /today, разделы: /topic")
    return "\n".join(lines), first is not None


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
                        text, has_words = morning_msg(chat_id)
                        bot.send_message(chat_id, text, reply_markup=word_markup() if has_words else None)
                    except Exception:
                        pass
        except Exception:
            pass


# ---------- меню команд (чтобы не вводить руками) ----------

def setup_commands():
    try:
        bot.set_my_commands(
            [
                types.BotCommand("today", "задание дня"),
                types.BotCommand("topic", "тема, разделы и книга"),
                types.BotCommand("next", "закрепить тему и открыть следующую"),
                types.BotCommand("word", "слово для заучивания"),
                types.BotCommand("words", "все слова темы"),
                types.BotCommand("done", "отметить выполненное за день"),
                types.BotCommand("question", "тема для монолога"),
                types.BotCommand("story", "факт для разговора"),
                types.BotCommand("report", "серия дней, книги, слова"),
                types.BotCommand("month", "испытание блока"),
                types.BotCommand("diary", "записать в дневник"),
                types.BotCommand("help", "все команды"),
            ]
        )
    except Exception as e:
        print("set_my_commands failed:", e)


# ---------- веб-порт для хостинга ----------

def web_loop():
    """Хостинги вроде Render ждут открытый порт — держим простой HTTP-ответ."""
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
    """Самопинг каждые 10 минут — приём торгового бота: бесплатный Render
    усыпляет сервисы без заходов, а здесь заходы есть всегда."""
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
    # 409 (конфликт за токен) и 401 (кривой токен) больше не убивают процесс:
    # ждём минуту и переподключаемся, пока висящий запрос Telegram не истечёт.
    while True:
        try:
            bot.infinity_polling(skip_pending=True)
        except Exception as e:
            print("polling упал, пробую снова через минуту:", e)
            time.sleep(60)
