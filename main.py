"""Телеграм-бот расписания БТК.

На Render работает через вебхук, локально через polling.

Переменные окружения:
  BOT_TOKEN            токен бота (обязательно)
  ADMIN_ID             Telegram ID администратора
  DATABASE_URL         строка подключения PostgreSQL; без неё используется SQLite
  RENDER_EXTERNAL_URL  Render задаёт сам
  PORT                 Render задаёт сам
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

import requests
import telebot
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, abort, request
from telebot.apihelper import ApiTelegramException
from waitress import serve

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("btk-bot")

# ---------- настройки ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "1702505914"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))

DEFAULT_GROUP = "401"
TZ = ZoneInfo("Europe/Minsk")
SCHEDULE_URL = ("https://www.bartc.by/index.php/ru/obuchayushchemusya/"
                "dnevnoe-otdelenie/tekushchee-raspisanie")
CACHE_SECONDS = 300
MESSAGE_LIMIT = 4000

WEEKDAYS = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ",
            "ПЯТНИЦА", "СУББОТА", "ВОСКРЕСЕНЬЕ"]

BTN_TODAY, BTN_TOMORROW, BTN_WEEK = "📅 Сегодня", "📆 Завтра", "📚 Неделя"
BTN_BELLS, BTN_HELP, BTN_SUB = "🔔 Звонки", "ℹ️ Помощь", "📢 Подписка"

if not BOT_TOKEN:
    sys.exit("Не найден BOT_TOKEN (файл .env или переменные окружения Render)")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()


def now_minsk():
    return datetime.now(TZ)


# ---------- база данных ----------
@contextmanager
def db():
    """Соединение на одну операцию: commit при успехе, всегда закрывается."""
    if DATABASE_URL:
        import psycopg
        conn = psycopg.connect(DATABASE_URL, connect_timeout=10)
    else:
        conn = sqlite3.connect("schedule.db", timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def query(sql, params=()):
    if DATABASE_URL:
        sql = sql.replace("?", "%s")
    with db() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def init_db():
    query("""CREATE TABLE IF NOT EXISTS users (
                 user_id BIGINT PRIMARY KEY,
                 group_name TEXT,
                 subscribed INTEGER DEFAULT 0,
                 created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    query("""CREATE TABLE IF NOT EXISTS subscribers (
                 user_id BIGINT PRIMARY KEY,
                 subscribed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    query("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)")


def get_group(user_id):
    rows = query("SELECT group_name FROM users WHERE user_id = ?", (user_id,))
    return (rows[0][0] if rows and rows[0][0] else DEFAULT_GROUP)


def set_group(user_id, group):
    query("""INSERT INTO users (user_id, group_name) VALUES (?, ?)
             ON CONFLICT (user_id) DO UPDATE SET group_name = excluded.group_name""",
          (user_id, group))


def is_subscribed(user_id):
    return bool(query("SELECT 1 FROM subscribers WHERE user_id = ?", (user_id,)))


def set_subscribed(user_id, value):
    if value:
        query("INSERT INTO subscribers (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
              (user_id,))
    else:
        query("DELETE FROM subscribers WHERE user_id = ?", (user_id,))


def subscriber_groups():
    rows = query("""SELECT s.user_id, u.group_name FROM subscribers s
                    LEFT JOIN users u ON u.user_id = s.user_id""")
    return [(user_id, group or DEFAULT_GROUP) for user_id, group in rows]


def load_snapshot():
    rows = query("SELECT value FROM state WHERE key = 'snapshot'")
    return json.loads(rows[0][0]) if rows else None


def save_snapshot(snapshot):
    query("""INSERT INTO state (key, value) VALUES ('snapshot', ?)
             ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
          (json.dumps(snapshot, ensure_ascii=False),))


# ---------- разбор расписания ----------
MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5, "июн": 6,
          "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12}
DATE_RE = re.compile(r"(\d{1,2})\s*[-./ ]\s*(\d{1,2}|[а-яё]{3,})(?:\s*[-./ ]\s*(\d{4}|\d{2}))?")


def parse_date(text, today=None):
    """'23-дек', '23.12', '23 декабря 2026' -> date; None, если не распознано."""
    today = today or now_minsk().date()
    match = DATE_RE.search(text.lower())
    if not match:
        return None
    day, month_text, year_text = match.groups()
    month = int(month_text) if month_text.isdigit() else MONTHS.get(month_text[:3])
    if not month:
        return None
    if year_text:
        years = [int(year_text) + (2000 if len(year_text) == 2 else 0)]
    else:
        years = [today.year - 1, today.year, today.year + 1]
    candidates = []
    for year in years:
        try:
            candidates.append(date(year, month, int(day)))
        except ValueError:
            pass
    # без года берём дату, ближайшую к сегодняшней (важно на стыке декабря и января)
    return min(candidates, key=lambda d: abs((d - today).days), default=None)


def lesson_order(lesson):
    number = lesson["num"]
    return (int(number) if number.isdigit() else 99, lesson["subgroup"])


def parse_html(html):
    """HTML страницы -> {группа: {ключ_даты: [пары]}}. Ключ — ISO-дата или исходный текст."""
    table = BeautifulSoup(html, "html.parser").find("table")
    if not table:
        raise ValueError("на странице нет таблицы с расписанием")
    schedule = {}
    for row in table.find_all("tr")[1:]:
        cells = [" ".join(td.get_text(" ", strip=True).split()) for td in row.find_all("td")]
        if len(cells) < 7:
            continue
        raw_date, group, num, subject, teacher, room, subgroup = cells[:7]
        if not raw_date or not group:
            continue
        parsed = parse_date(raw_date)
        key = parsed.isoformat() if parsed else raw_date
        schedule.setdefault(group, {}).setdefault(key, []).append(
            {"num": num, "subject": subject, "teacher": teacher,
             "room": room, "subgroup": subgroup})
    if not schedule:
        # пустой результат — это сбой сайта или вёрстки, а не «расписание отменили»
        raise ValueError("в таблице не найдено ни одной пары")
    for dates in schedule.values():
        for lessons in dates.values():
            lessons.sort(key=lesson_order)
    return schedule


_cache = {"data": None, "at": 0.0}
_cache_lock = threading.Lock()


def get_schedule(force=False):
    """Возвращает (расписание, устарело_ли). Расписание None, если получить не удалось."""
    with _cache_lock:
        if not force and _cache["data"] and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return _cache["data"], False
        try:
            response = requests.get(SCHEDULE_URL, timeout=15,
                                    headers={"User-Agent": "Mozilla/5.0 BTK-schedule-bot"})
            response.raise_for_status()
            response.encoding = "utf-8"
            _cache.update(data=parse_html(response.text), at=time.monotonic())
            return _cache["data"], False
        except Exception as error:
            log.warning("Не удалось загрузить расписание: %s", error)
            return _cache["data"], True


# ---------- звонки ----------
def _bells(*pairs):
    return {number: pair for number, pair in enumerate(pairs, 1)}


_MORNING = (("8.00 – 8.45", "8.55 – 9.40"), ("9.50 – 10.35", "11.00 – 11.45"),
            ("12.20 – 13.05", "13.15 – 14.00"))
_REGULAR = _bells(*_MORNING, ("14.10 – 14.55", "15.05 – 15.50"),
                  ("16.00 – 16.45", "16.55 – 17.40"), ("17.50 – 18.35", "18.45 – 19.30"))
BELLS = {
    0: _REGULAR,
    1: _bells(*_MORNING, ("15.05 – 15.50", "16.00 – 16.45"),
              ("16.55 – 17.40", "17.50 – 18.35"), ("18.45 – 19.30", "19.40 – 20.25")),
    2: _REGULAR,
    3: _bells(*_MORNING, ("14.45 – 15.30", "15.40 – 16.25"),
              ("16.35 – 17.20", "17.30 – 18.15"), ("18.25 – 19.10", "19.20 – 20.05")),
    4: _REGULAR,
    5: _bells(("8.00 – 8.45", "8.55 – 9.40"), ("9.50 – 10.35", "10.45 – 11.30"),
              ("11.50 – 12.35", "12.40 – 13.25"), ("13.35 – 14.20", "14.30 – 15.15"),
              ("15.25 – 16.10", "16.20 – 17.05")),
}
BELL_NOTES = {1: "⏰ <b>Классный час:</b> 14.10 – 14.55",
              3: "⏰ <b>Часы информации:</b> 14.10 – 14.35"}


def lesson_time(number, weekday):
    pair = BELLS.get(weekday, {}).get(int(number)) if number.isdigit() else None
    if not pair:
        return None
    return f"{pair[0].split(' – ')[0]} – {pair[1].split(' – ')[1]}"


def bells_text(day):
    weekday = day.weekday()
    header = "🔔 <b>РАСПИСАНИЕ ЗВОНКОВ</b>"
    if weekday == 6:
        header = "🎉 Сегодня выходной. Звонки на понедельник:\n\n" + header
        weekday = 0
    blocks = [f"{header}\n📅 <b>{WEEKDAYS[weekday]}</b>"]
    for number, (first, second) in BELLS[weekday].items():
        blocks.append(f"<b>{number} пара:</b>\n  ⏱️ {first} (1 подгруппа)\n  ⏱️ {second} (2 подгруппа)")
    if weekday in BELL_NOTES:
        blocks.append(BELL_NOTES[weekday])
    return "\n\n".join(blocks)


# ---------- оформление ----------
def format_date(key):
    try:
        day = date.fromisoformat(key)
    except ValueError:
        return f"📅 <b>{escape(key)}</b>", None
    return f"📅 <b>{day:%d.%m} ({WEEKDAYS[day.weekday()]})</b>", day.weekday()


def format_lesson(lesson, weekday):
    lines = [f"<b>{escape(lesson['num'])} пара:</b> <b>{escape(lesson['subject'])}</b>"]
    if lesson["subgroup"]:
        lines.append(f"👥 Подгруппа: {escape(lesson['subgroup'])}")
    if lesson["teacher"]:
        lines.append(f"👨‍🏫 {escape(lesson['teacher'])}")
    if lesson["room"]:
        lines.append(f"🚪 Кабинет: {escape(lesson['room'])}")
    when = lesson_time(lesson["num"], weekday) if weekday is not None else None
    if when:
        lines.append(f"⏱️ {when}")
    return "\n".join(lines)


def schedule_blocks(group, dates, title):
    blocks = [f"📚 <b>РАСПИСАНИЕ {title}</b>\n👥 <b>Группа {escape(group)}</b>"]
    for key in sorted(dates):
        header, weekday = format_date(key)
        for index, lesson in enumerate(dates[key]):
            prefix = f"{header}\n──────────────────\n" if index == 0 else ""
            blocks.append(prefix + format_lesson(lesson, weekday))
    return blocks


def split_message(blocks):
    """Склеивает блоки в сообщения, не разрывая HTML-теги посередине."""
    parts, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) + 2 > MESSAGE_LIMIT:
            parts.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    return parts + [current] if current else parts


def build_answer(group, period, today=None):
    today = today or now_minsk().date()
    schedule, stale = get_schedule()
    if schedule is None:
        return ["😕 Сайт колледжа сейчас недоступен. Попробуй позже."]
    dates = schedule.get(group)
    if not dates:
        return [f"😕 Группы {escape(group)} нет в текущем расписании. Проверь номер."]

    if period == "week":
        # прошедшие дни не показываем; нераспознанные даты оставляем
        shown = {k: v for k, v in dates.items() if k >= today.isoformat() or not k[:4].isdigit()}
        title = "НА БЛИЖАЙШИЕ ДНИ"
    else:
        target = today + timedelta(days=1 if period == "tomorrow" else 0)
        key = target.isoformat()
        shown = {key: dates[key]} if key in dates else {}
        title = "НА ЗАВТРА" if period == "tomorrow" else "НА СЕГОДНЯ"

    if not shown:
        return [f"😕 <b>{title.capitalize()}:</b> для группы {escape(group)} пар не найдено."]
    blocks = schedule_blocks(group, shown, title)
    if stale:
        blocks.append("⚠️ <i>Сайт не отвечает, это последняя сохранённая копия.</i>")
    return split_message(blocks)


# ---------- уведомления ----------
def changed_dates(old, new, today):
    """Даты начиная с сегодняшней, где расписание группы изменилось."""
    keys = set(old) | set(new)
    return sorted(k for k in keys
                  if (k >= today.isoformat() or not k[:4].isdigit()) and old.get(k) != new.get(k))


def check_updates():
    try:
        schedule, stale = get_schedule(force=True)
        if stale or schedule is None:
            return
        old = load_snapshot()
        # сначала сохраняем, чтобы после падения не разослать то же самое повторно
        save_snapshot(schedule)
        if old is None:
            log.info("Сохранён первый снимок расписания")
            return
        today = now_minsk().date()
        for user_id, group in subscriber_groups():
            changed = changed_dates(old.get(group, {}), schedule.get(group, {}), today)
            if changed:
                notify(user_id, group, changed)
    except Exception:
        log.exception("Ошибка при проверке обновлений")


def notify(user_id, group, changed):
    days = "\n".join(format_date(key)[0] for key in changed)
    try:
        bot.send_message(user_id,
                         f"🔔 <b>Изменилось расписание группы {escape(group)}</b>\n\n{days}\n\n"
                         f"Нажми {BTN_WEEK}, чтобы посмотреть.")
        time.sleep(0.05)
    except ApiTelegramException as error:
        if error.error_code == 403:  # пользователь заблокировал бота
            set_subscribed(user_id, False)
        log.warning("Не отправлено %s: %s", user_id, error)
    except Exception as error:
        log.warning("Не отправлено %s: %s", user_id, error)


# ---------- обработчики ----------
def main_keyboard():
    markup = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add(BTN_TODAY, BTN_TOMORROW, BTN_WEEK)
    markup.add(BTN_BELLS, BTN_HELP, BTN_SUB)
    return markup


def subscription_view(user_id):
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    markup.add(telebot.types.InlineKeyboardButton("✅ Подписаться", callback_data="subscribe"),
               telebot.types.InlineKeyboardButton("❌ Отписаться", callback_data="unsubscribe"))
    status = "✅ Подписан" if is_subscribed(user_id) else "❌ Не подписан"
    text = (f"📢 <b>Управление подпиской</b>\n\nТекущий статус: {status}\n\n"
            "🔔 Уведомление придёт, когда изменится расписание твоей группы.")
    return text, markup


@bot.message_handler(commands=["start"])
def on_start(message):
    bot.send_message(message.chat.id,
                     "👋 <b>Привет! Я бот расписания БТК</b>\n\n"
                     f"Сейчас твоя группа: <b>{escape(get_group(message.chat.id))}</b>\n"
                     "Чтобы сменить её, просто отправь номер группы.",
                     reply_markup=main_keyboard())


@bot.message_handler(commands=["help"])
@bot.message_handler(func=lambda m: m.text == BTN_HELP)
def on_help(message):
    bot.send_message(message.chat.id,
                     "ℹ️ <b>ПОМОЩЬ</b>\n\n"
                     "• Отправь номер группы, чтобы сохранить её\n"
                     f"• {BTN_TODAY}, {BTN_TOMORROW}, {BTN_WEEK}: расписание занятий\n"
                     f"• {BTN_BELLS}: расписание звонков\n"
                     f"• {BTN_SUB} или /subscribe, /unsubscribe: уведомления\n\n"
                     "🛠️ <b>Разработчик:</b> Михась",
                     reply_markup=main_keyboard())


@bot.message_handler(commands=["subscribe", "unsubscribe"])
def on_subscribe_command(message):
    subscribe = message.text.startswith("/subscribe")
    set_subscribed(message.chat.id, subscribe)
    bot.send_message(message.chat.id,
                     "✅ Ты подписан на уведомления." if subscribe else "❌ Ты отписан от уведомлений.")


@bot.message_handler(commands=["stats"])
def on_stats(message):
    if message.chat.id != ADMIN_ID:
        bot.send_message(message.chat.id, "❌ Эта команда только для администратора")
        return
    bot.send_message(message.chat.id, f"📊 Подписчиков: {len(subscriber_groups())}")


@bot.message_handler(func=lambda m: m.text == BTN_SUB)
def on_subscription_menu(message):
    text, markup = subscription_view(message.chat.id)
    bot.send_message(message.chat.id, text, reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data in ("subscribe", "unsubscribe"))
def on_subscription_button(call):
    user_id = call.message.chat.id
    set_subscribed(user_id, call.data == "subscribe")
    bot.answer_callback_query(call.id, "Готово")
    text, markup = subscription_view(user_id)
    try:
        bot.edit_message_text(text, user_id, call.message.message_id, reply_markup=markup)
    except ApiTelegramException as error:
        if "message is not modified" not in str(error):
            log.warning("Не удалось обновить меню: %s", error)


@bot.message_handler(func=lambda m: m.text == BTN_BELLS)
def on_bells(message):
    bot.send_message(message.chat.id, bells_text(now_minsk().date()))


@bot.message_handler(func=lambda m: m.text in (BTN_TODAY, BTN_TOMORROW, BTN_WEEK))
def on_schedule(message):
    period = {BTN_TODAY: "today", BTN_TOMORROW: "tomorrow", BTN_WEEK: "week"}[message.text]
    bot.send_chat_action(message.chat.id, "typing")
    for part in build_answer(get_group(message.chat.id), period):
        bot.send_message(message.chat.id, part)


@bot.message_handler(content_types=["text"])
def on_group(message):
    group = message.text.strip()
    if not re.fullmatch(r"(?=.*\d)[0-9A-Za-zА-Яа-яЁё/-]{1,12}", group):
        bot.send_message(message.chat.id, "Отправь номер группы (например, 401) или нажми кнопку.",
                         reply_markup=main_keyboard())
        return
    set_group(message.chat.id, group)
    schedule, _ = get_schedule()
    note = ("\n⚠️ В текущем расписании такой группы нет, проверь номер."
            if schedule and group not in schedule else "")
    bot.send_message(message.chat.id, f"✅ <b>Группа {escape(group)} сохранена.</b>{note}",
                     reply_markup=main_keyboard())


# ---------- веб-сервер ----------
app = Flask(__name__)


@app.get("/")
def home():
    return "Бот расписания БТК работает!"


@app.get("/ping")
def ping():
    return "pong"


@app.post("/telegram")
def telegram_webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        abort(403)
    bot.process_new_updates([telebot.types.Update.de_json(request.get_data(as_text=True))])
    return "ok"


# ---------- запуск ----------
def start_scheduler():
    scheduler = BackgroundScheduler(timezone=TZ)
    options = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 300}
    scheduler.add_job(check_updates, CronTrigger(hour="9-20", minute="*/20", timezone=TZ), **options)
    scheduler.add_job(check_updates, "date", run_date=now_minsk() + timedelta(seconds=10), **options)
    scheduler.start()


def main():
    init_db()
    if BASE_URL and not DATABASE_URL:
        log.warning("DATABASE_URL не задан: на Render база SQLite стирается при перезапуске")
    start_scheduler()
    if BASE_URL:
        bot.set_webhook(url=f"{BASE_URL}/telegram", secret_token=WEBHOOK_SECRET,
                        allowed_updates=["message", "callback_query"])
        log.info("Вебхук установлен, порт %s", PORT)
        serve(app, host="0.0.0.0", port=PORT)
    else:
        threading.Thread(target=serve, args=(app,),
                         kwargs={"host": "0.0.0.0", "port": PORT}, daemon=True).start()
        bot.remove_webhook()
        log.info("Локальный режим (polling)")
        bot.infinity_polling()


if __name__ == "__main__":
    main()
