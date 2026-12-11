import os
import sys
import subprocess
from datetime import datetime, timedelta
import time
import sqlite3
import hashlib
import json
import re
from threading import Lock
import requests
from bs4 import BeautifulSoup

# ---------- Защита от двойного запуска (в пределах контейнера) ----------
try:
    import fcntl
    def hard_single_instance():
        lock_file = '/tmp/bot.lock'
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.write(fd, str(os.getpid()).encode())
                print("✅ Защита активна: это единственный экземпляр")
                return True
            except (IOError, OSError):
                print("❌ Бот уже запущен в другом процессе! Выход.")
                sys.exit(1)
        except Exception as e:
            print(f"⚠️ Ошибка защиты: {e}")
            return False
    hard_single_instance()
except ImportError:
    print("⚠️ fcntl недоступен (Windows), защита пропущена")

# ---------- Установка библиотек ----------
print("🔄 Проверка библиотек...")
packages = ['pytelegrambotapi', 'requests', 'beautifulsoup4', 'lxml',
            'python-dotenv', 'flask', 'apscheduler', 'cloudscraper']
for package in packages:
    try:
        __import__(package.replace('-', '_'))
        print(f"✅ {package}")
    except ImportError:
        print(f"📦 Устанавливаю {package}...")
        subprocess.check_call([sys.executable, '-m', 'pip', 'install', package])

import telebot
from dotenv import load_dotenv
from flask import Flask
from threading import Thread
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

print("✅ Библиотеки загружены")

# ---------- Flask ----------
app = Flask(__name__)

@app.route('/ping')
def ping():
    return "pong"

@app.route('/')
def home():
    return "Бот расписания БТК работает!"

def run_flask():
    app.run(host='0.0.0.0', port=8080)

def keep_alive():
    t = Thread(target=run_flask)
    t.daemon = True
    t.start()
    print("🌐 Flask на порту 8080")

# ---------- Токен ----------
load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN')
if not BOT_TOKEN:
    print("❌ Нет BOT_TOKEN в .env")
    sys.exit(1)

bot = telebot.TeleBot(BOT_TOKEN)
YOUR_USER_ID = 1702505914

# ---------- Настройки ----------
NOTIFICATIONS_ENABLED = True
subscribed_users = set()
subscribers_lock = Lock()

# ---------- БД ----------
def init_db():
    conn = sqlite3.connect('schedule.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (user_id INTEGER PRIMARY KEY, group_name TEXT,
                  subscribed INTEGER DEFAULT 0,
                  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    c.execute('''CREATE TABLE IF NOT EXISTS subscribers
                 (user_id INTEGER PRIMARY KEY,
                  subscribed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    c.execute('''CREATE TABLE IF NOT EXISTS schedule_hash
                 (id INTEGER PRIMARY KEY CHECK (id = 1),
                  hash_value TEXT,
                  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    conn.commit()
    conn.close()
    print("💾 БД готова")
    load_previous_hash()
    load_subscribers()

def load_previous_hash():
    global previous_schedule_hash
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("SELECT hash_value FROM schedule_hash WHERE id = 1")
        row = c.fetchone()
        if row:
            previous_schedule_hash = row[0]
            print(f"📋 Хеш загружен: {previous_schedule_hash[:8]}...")
        conn.close()
    except Exception as e:
        print(f"❌ Ошибка загрузки хеша: {e}")

def save_hash(h):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO schedule_hash (id, hash_value, updated_at) VALUES (1, ?, CURRENT_TIMESTAMP)", (h,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"❌ Ошибка сохранения хеша: {e}")

def load_subscribers():
    global subscribed_users
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("SELECT user_id FROM subscribers")
        rows = c.fetchall()
        with subscribers_lock:
            subscribed_users = set(r[0] for r in rows)
        conn.close()
        print(f"📋 Подписчиков: {len(subscribed_users)}")
    except Exception as e:
        print(f"❌ Ошибка загрузки подписчиков: {e}")

def save_subscriber(user_id):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO subscribers (user_id) VALUES (?)", (user_id,))
        c.execute("UPDATE users SET subscribed = 1 WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()
        with subscribers_lock:
            subscribed_users.add(user_id)
    except Exception as e:
        print(f"❌ Ошибка сохранения подписчика: {e}")

def remove_subscriber(user_id):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("DELETE FROM subscribers WHERE user_id = ?", (user_id,))
        c.execute("UPDATE users SET subscribed = 0 WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()
        with subscribers_lock:
            subscribed_users.discard(user_id)
    except Exception as e:
        print(f"❌ Ошибка удаления подписчика: {e}")

def save_user_group(user_id, group_name):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO users (user_id, group_name) VALUES (?, ?)", (user_id, group_name))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"❌ Ошибка сохранения группы: {e}")
        return False

def get_user_group(user_id):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("SELECT group_name FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception as e:
        print(f"❌ Ошибка получения группы: {e}")
        return None

init_db()

# ---------- Парсинг (как в рабочем скрипте) ----------
def norm(s):
    return (s or '').strip().lower().replace(' ', '').replace('-', '').replace('.', '')

def norm_date(s):
    return (s or '').lower().replace('.', '').replace('-', '').replace(' ', '').strip()

def fetch_html(url: str, use_cloudscraper: bool = False) -> str:
    """Загрузка HTML. По умолчанию requests (как в рабочем скрипте)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Referer": "https://bartc.by/",
    }

    if use_cloudscraper:
        try:
            import cloudscraper
            scraper = cloudscraper.create_scraper(
                browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False}
            )
            r = scraper.get(url, headers=headers, timeout=30)
        except ImportError:
            r = requests.get(url, headers=headers, timeout=30)
    else:
        r = requests.get(url, headers=headers, timeout=30)

    r.raise_for_status()
    if r.encoding.lower() not in ("utf-8", "utf8"):
        r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def parse_schedule_html(html: str):
    soup = BeautifulSoup(html, "lxml")

    table = soup.find("table", id="at_107")
    if table is None:
        for t in soup.find_all("table"):
            headers = [th.get_text(strip=True) for th in t.find_all("th")]
            if "Дата" in headers and "Группа" in headers:
                table = t
                break

    if table is None:
        raise RuntimeError("Таблица расписания не найдена на странице")

    headers = [th.get_text(strip=True) for th in table.find_all("th")]
    rows = []
    tbody = table.find("tbody") or table
    for tr in tbody.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if not cells:
            continue
        while len(cells) < len(headers):
            cells.append("")
        rows.append(dict(zip(headers, cells[:len(headers)])))
    return headers, rows


def parse_bartc_schedule():
    """
    Совместимая обёртка для бота: возвращает список в формате
    (date, group, pair_number, subject, teacher, room, subgroup).
    """
    urls = [
        "https://bartc.by/index.php/ru/obuchayushchemusya/dnevnoe-otdelenie/tekushchee-raspisanie",
        "https://www.bartc.by/index.php/ru/obuchayushchemusya/dnevnoe-otdelenie/tekushchee-raspisanie",
    ]

    last_err = None
    for url in urls:
        try:
            print(f"📡 Загрузка: {url}")
            html = fetch_html(url, use_cloudscraper=False)
            headers, rows = parse_schedule_html(html)
            print(f"✅ Заголовки: {headers}")
            print(f"✅ Строк: {len(rows)}")

            if not rows:
                print("⚠️ Таблица пустая, пробуем следующий URL")
                continue

            result = []
            for r in rows:
                result.append({
                    'date': r.get('Дата', '').strip(),
                    'group': r.get('Группа', '').strip(),
                    'pair_number': r.get('Пара', '').strip(),
                    'subject': r.get('Дисциплина', '').strip(),
                    'teacher': r.get('Преподаватель', '').strip(),
                    'room': r.get('Кабинет', '').strip(),
                    'subgroup': r.get('Подгр', '').strip(),
                })

            groups = sorted({x['group'] for x in result if x['group']})
            print(f"👥 Группы: {groups[:30]}{'...' if len(groups) > 30 else ''}")
            return result

        except Exception as e:
            last_err = e
            print(f"⚠️ Ошибка {url}: {e}")

    print(f"❌ Расписание не получено: {last_err}")
    return None


def get_schedule_from_site(group_name):
    print(f"\n{'='*50}\n🔍 Группа: {group_name}\n{'='*50}")
    all_schedule = parse_bartc_schedule()
    if not all_schedule:
        return []

    target = norm(group_name)
    result = []

    for item in all_schedule:
        if norm(item['group']) == target:
            result.append({
                'date': item['date'],
                'lesson_num': item['pair_number'],
                'subject': item['subject'],
                'teacher': item['teacher'],
                'room': item['room']
            })

    # Фолбэк по цифрам (если группа записана как "гр. 119")
    if not result:
        target_digits = re.findall(r'\d+', target)
        if target_digits:
            main = target_digits[0]
            for item in all_schedule:
                item_digits = re.findall(r'\d+', norm(item['group']))
                if item_digits and main in item_digits:
                    result.append({
                        'date': item['date'],
                        'lesson_num': item['pair_number'],
                        'subject': item['subject'],
                        'teacher': item['teacher'],
                        'room': item['room']
                    })

    result.sort(key=lambda x: (norm_date(x['date']), int(x['lesson_num']) if x['lesson_num'].isdigit() else 0))
    print(f"✅ Найдено {len(result)} занятий для {group_name}")
    return result


def get_all_groups_schedule():
    all_schedule = parse_bartc_schedule()
    if not all_schedule:
        return []
    return [{
        'date': x['date'], 'group': x['group'], 'lesson_num': x['pair_number'],
        'subject': x['subject'], 'teacher': x['teacher'], 'room': x['room']
    } for x in all_schedule]


def get_schedule_hash():
    try:
        s = get_all_groups_schedule()
        return hashlib.md5(json.dumps(s, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    except Exception as e:
        print(f"❌ Ошибка хеша: {e}")
        return None

# ---------- Уведомления ----------
previous_schedule_hash = None

def notify_all_users():
    with subscribers_lock:
        if not subscribed_users:
            print("📭 Нет подписчиков")
            return
        users = list(subscribed_users)

    msg = (
        "🔔 <b>ОБНОВЛЕНИЕ РАСПИСАНИЯ!</b>\n\n"
        "На сайте колледжа появились изменения.\n"
        "Нажми 📚 Неделя, чтобы посмотреть.\n\n"
        f"📅 <i>{datetime.now().strftime('%d.%m.%Y %H:%M')}</i>"
    )

    ok = 0
    for uid in users:
        try:
            bot.send_message(uid, msg, parse_mode='HTML')
            ok += 1
            time.sleep(0.05)
        except Exception as e:
            print(f"❌ {uid}: {e}")
            if "blocked" in str(e).lower():
                remove_subscriber(uid)
    print(f"📨 Отправлено {ok}")

def check_schedule_updates():
    global previous_schedule_hash
    print(f"\n{'='*50}\n🔄 Проверка ({datetime.now().strftime('%H:%M')})")
    try:
        h = get_schedule_hash()
        if not h:
            return
        if previous_schedule_hash and h != previous_schedule_hash:
            print("✅ ИЗМЕНЕНИЯ!")
            save_hash(h)
            if NOTIFICATIONS_ENABLED:
                notify_all_users()
        else:
            print("ℹ️ Без изменений")
        previous_schedule_hash = h
    except Exception as e:
        print(f"❌ {e}")
    print('='*50)

def start_scheduler():
    s = BackgroundScheduler()
    s.add_job(check_schedule_updates, trigger=CronTrigger(minute='*/20', hour='9-20'), id='checker', replace_existing=True)
    s.add_job(check_schedule_updates, trigger='date', id='initial')
    s.start()
    print("⏰ Планировщик запущен (каждые 20 мин, 9:00–20:00)")
    return s

# ---------- Звонки ----------
def get_bell_schedule(day):
    days = {0: "ПОНЕДЕЛЬНИК", 1: "ВТОРНИК", 2: "СРЕДА", 3: "ЧЕТВЕРГ", 4: "ПЯТНИЦА", 5: "СУББОТА", 6: "ВОСКРЕСЕНЬЕ"}
    name = days.get(day, "")

    mwf = [("1 пара", "8.00 – 8.45", "8.55 – 9.40"), ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
           ("3 пара", "12.20 – 13.05", "13.15 – 14.00"), ("4 пара", "14.10 – 14.55", "15.05 – 15.50"),
           ("5 пара", "16.00 – 16.45", "16.55 – 17.40"), ("6 пара", "17.50 – 18.35", "18.45 – 19.30")]
    tue = [("1 пара", "8.00 – 8.45", "8.55 – 9.40"), ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
           ("3 пара", "12.20 – 13.05", "13.15 – 14.00"), ("4 пара", "15.05 – 15.50", "16.00 – 16.45"),
           ("5 пара", "16.55 – 17.40", "17.50 – 18.35"), ("6 пара", "18.45 – 19.30", "19.40 – 20.25")]
    thu = [("1 пара", "8.00 – 8.45", "8.55 – 9.40"), ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
           ("3 пара", "12.20 – 13.05", "13.15 – 14.00"), ("4 пара", "14.45 – 15.30", "15.40 – 16.25"),
           ("5 пара", "16.35 – 17.20", "17.30 – 18.15"), ("6 пара", "18.25 – 19.10", "19.20 – 20.05")]
    sat = [("1 пара", "8.00 – 8.45", "8.55 – 9.40"), ("2 пара", "9.50 – 10.35", "10.45 – 11.30"),
           ("3 пара", "11.50 – 12.35", "12.40 – 13.25"), ("4 пара", "13.35 – 14.20", "14.30 – 15.15"),
           ("5 пара", "15.25 – 16.10", "16.20 – 17.05")]

    if day in [0, 2, 4]:
        sch, sp = mwf, ""
    elif day == 1:
        sch, sp = tue, "\n⏰ <b>Классный час:</b> 14.10 – 14.55\n"
    elif day == 3:
        sch, sp = thu, "\n⏰ <b>Часы информации:</b> 14.10 – 14.35\n"
    elif day == 5:
        sch, sp = sat, ""
    else:
        return "🎉 Воскресенье — выходной!"

    text = f"🔔 <b>РАСПИСАНИЕ ЗВОНКОВ</b>\n📅 <b>{name}</b>\n══════════════════════\n\n"
    for lesson, a, b in sch:
        text += f"<b>{lesson}:</b>\n  ⏱️ <b>{a}</b> (1 подгр.)\n  ⏱️ <b>{b}</b> (2 подгр.)\n\n"
    return text + sp + "══════════════════════"

def get_lesson_time(num, day):
    mwf = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00", 4: "14.10 – 15.50", 5: "16.00 – 17.40", 6: "17.50 – 19.30"}
    tue = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00", 4: "15.05 – 16.45", 5: "16.55 – 18.35", 6: "18.45 – 20.25"}
    thu = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00", 4: "14.45 – 16.25", 5: "16.35 – 18.15", 6: "18.25 – 20.05"}
    sat = {1: "8.00 – 9.40", 2: "9.50 – 11.30", 3: "11.50 – 13.25", 4: "13.35 – 15.15", 5: "15.25 – 17.05"}
    if day in [0, 2, 4]: return mwf.get(num)
    if day == 1: return tue.get(num)
    if day == 3: return thu.get(num)
    if day == 5: return sat.get(num)
    return None

def format_schedule(schedule, group, target_day, period_name):
    if not schedule:
        return f"😕 Нет расписания для группы {group}"
    days_ru = {0: "ПОНЕДЕЛЬНИК", 1: "ВТОРНИК", 2: "СРЕДА", 3: "ЧЕТВЕРГ", 4: "ПЯТНИЦА", 5: "СУББОТА", 6: "ВОСКРЕСЕНЬЕ"}
    text = f"📚 <b>РАСПИСАНИЕ {period_name}</b>\n👥 <b>Группа {group}</b>\n"
    if period_name in ["СЕГОДНЯ", "ЗАВТРА"]:
        text += f"📅 <b>{days_ru[target_day]}</b>\n"
    text += "══════════════════════\n"

    dates = {}
    for it in schedule:
        dates.setdefault(it['date'], []).append(it)

    total = 0
    for date in sorted(dates.keys()):
        text += f"\n📅 <b>{date}</b>\n──────────────────\n"
        for it in sorted(dates[date], key=lambda x: int(x['lesson_num']) if x['lesson_num'].isdigit() else 0):
            total += 1
            text += f"<b>{it['lesson_num']} пара:</b>\n📖 <b>{it['subject']}</b>\n👨‍🏫 {it['teacher']}\n🚪 Каб.: {it['room']}\n"
            if it['lesson_num'].isdigit():
                t = get_lesson_time(int(it['lesson_num']), target_day)
                if t: text += f"⏱️ {t}\n"
            text += "\n"
    text += "══════════════════════\n"
    text += f"📊 <b>Всего пар:</b> {total}"
    return text

# ---------- Меню ----------
def show_subscription_menu(message):
    m = telebot.types.InlineKeyboardMarkup(row_width=2)
    m.add(
        telebot.types.InlineKeyboardButton("✅ Подписаться", callback_data='subscribe'),
        telebot.types.InlineKeyboardButton("❌ Отписаться", callback_data='unsubscribe'),
        telebot.types.InlineKeyboardButton("📊 Статус", callback_data='status'),
    )
    with subscribers_lock:
        st = "✅ Подписан" if message.chat.id in subscribed_users else "❌ Не подписан"
    bot.send_message(message.chat.id,
        f"📢 <b>Управление подпиской</b>\n\nТекущий статус: {st}\n\n🔔 При изменении расписания придёт уведомление.",
        parse_mode='HTML', reply_markup=m)

@bot.message_handler(commands=['start'])
def start(message):
    m = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    m.add('📅 Сегодня', '📆 Завтра', '📚 Неделя')
    m.add('🔔 Звонки', 'ℹ️ Помощь', '📢 Подписка')
    bot.send_message(message.chat.id,
        "👋 <b>Бот расписания БТК</b>\n\n"
        "1. Отправь номер группы (например, 119)\n"
        "2. Нажимай кнопки\n\n"
        "📅 Сегодня / 📆 Завтра / 📚 Неделя — расписание\n"
        "🔔 Звонки — расписание звонков\n"
        "📢 Подписка — уведомления об изменениях",
        parse_mode='HTML', reply_markup=m)

@bot.message_handler(commands=['subscribe'])
def subscribe(message):
    uid = message.chat.id
    with subscribers_lock:
        if uid in subscribed_users:
            bot.send_message(uid, "ℹ️ Ты уже подписан!", parse_mode='HTML'); return
    save_subscriber(uid)
    bot.send_message(uid, "✅ <b>Ты подписан на уведомления!</b>", parse_mode='HTML')

@bot.message_handler(commands=['unsubscribe'])
def unsubscribe(message):
    uid = message.chat.id
    with subscribers_lock:
        if uid not in subscribed_users:
            bot.send_message(uid, "ℹ️ Ты не подписан.", parse_mode='HTML'); return
    remove_subscriber(uid)
    bot.send_message(uid, "❌ <b>Ты отписан.</b>", parse_mode='HTML')

@bot.message_handler(commands=['stats'])
def stats(message):
    if message.chat.id != YOUR_USER_ID:
        bot.send_message(message.chat.id, "❌ Только для админа"); return
    with subscribers_lock:
        n = len(subscribed_users)
    bot.send_message(message.chat.id, f"📊 Подписчиков: {n}", parse_mode='HTML')

@bot.callback_query_handler(func=lambda c: True)
def cb(call):
    uid = call.message.chat.id
    if call.data == 'subscribe':
        with subscribers_lock:
            if uid in subscribed_users:
                bot.answer_callback_query(call.id, "✅ Уже подписан"); return
            subscribed_users.add(uid)
        save_subscriber(uid)
        bot.answer_callback_query(call.id, "✅ Подписан")
    elif call.data == 'unsubscribe':
        with subscribers_lock:
            if uid not in subscribed_users:
                bot.answer_callback_query(call.id, "❌ Не подписан"); return
            subscribed_users.discard(uid)
        remove_subscriber(uid)
        bot.answer_callback_query(call.id, "❌ Отписан")
    elif call.data == 'status':
        with subscribers_lock:
            st = "✅ Подписан" if uid in subscribed_users else "❌ Не подписан"
        bot.answer_callback_query(call.id, st)
    with subscribers_lock:
        st = "✅ Подписан" if uid in subscribed_users else "❌ Не подписан"
    try:
        bot.edit_message_text(
            f"📢 <b>Управление подпиской</b>\n\nТекущий статус: {st}\n\n🔔 При изменении расписания придёт уведомление.",
            call.message.chat.id, call.message.message_id, parse_mode='HTML',
            reply_markup=call.message.reply_markup)
    except:
        pass

@bot.message_handler(func=lambda m: True)
def handle(message):
    t = message.text
    uid = message.chat.id
    if t == '📅 Сегодня': show_schedule(message, 'today')
    elif t == '📆 Завтра': show_schedule(message, 'tomorrow')
    elif t == '📚 Неделя': show_schedule(message, 'week')
    elif t == '🔔 Звонки': show_bells(message)
    elif t == 'ℹ️ Помощь': show_help(message)
    elif t == '📢 Подписка': show_subscription_menu(message)
    else:
        g = (t or '').strip()
        if not g:
            bot.send_message(uid, "❌ Отправь номер группы (например, 119)"); return
        if save_user_group(uid, g):
            bot.send_message(uid, f"✅ <b>Группа {g} сохранена!</b>", parse_mode='HTML')
        else:
            bot.send_message(uid, "❌ Ошибка сохранения группы")

def show_bells(message):
    today = datetime.now().weekday()
    text = get_bell_schedule(today)
    tomorrow = (today + 1) % 7
    tname = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"][tomorrow]
    bot.send_message(message.chat.id, f"{text}\n\n📌 <b>Завтра ({tname}):</b> нажми 📆 Завтра", parse_mode='HTML')

def show_help(message):
    bot.send_message(message.chat.id,
        "ℹ️ <b>Помощь</b>\n\n"
        "• Отправь номер группы — сохранить\n"
        "• 📅 Сегодня / 📆 Завтра / 📚 Неделя — расписание\n"
        "• 🔔 Звонки — звонки\n"
        "• 📢 Подписка — уведомления\n"
        "• /subscribe, /unsubscribe",
        parse_mode='HTML')

def show_schedule(message, period):
    os.environ['TZ'] = 'Europe/Minsk'
    try: time.tzset()
    except: pass

    group = (get_user_group(message.chat.id) or '').strip()
    if not group:
        bot.send_message(message.chat.id, "❌ Сначала отправь номер группы (например, 119)"); return

    msg = bot.send_message(message.chat.id, f"🔍 <b>Ищу расписание для группы {group}...</b>", parse_mode='HTML')
    schedule = get_schedule_from_site(group)

    if not schedule:
        bot.edit_message_text(
            "😕 <b>Не удалось найти расписание.</b>\n\n"
            "Проверь номер группы или попробуй позже.\n"
            "В логах Render видно, что вернул сайт.",
            message.chat.id, msg.message_id, parse_mode='HTML')
        return

    all_dates = sorted(set(x['date'] for x in schedule))
    now = datetime.now()
    months = {1:'янв',2:'фев',3:'март',4:'апр',5:'мая',6:'июн',7:'июл',8:'авг',9:'сен',10:'окт',11:'ноя',12:'дек'}
    today_str = f"{now.day:02d}-{months[now.month]}"
    tomorrow_str = f"{(now + timedelta(days=1)).day:02d}-{months[(now + timedelta(days=1)).month]}"
    wd = now.weekday()

    if period == 'today':
        target_date = today_str
        filtered = [x for x in schedule if norm_date(x['date']) == norm_date(target_date)]
        if not filtered:
            bot.edit_message_text(
                f"😕 <b>Нет расписания на сегодня</b>\n\nДля группы {group} нет занятий на {target_date}.\n\n"
                f"📅 Доступные даты:\n" + "\n".join(all_dates[:10]),
                message.chat.id, msg.message_id, parse_mode='HTML')
            return
        text = format_schedule(filtered, group, wd, "СЕГОДНЯ")

    elif period == 'tomorrow':
        target_date = tomorrow_str
        filtered = [x for x in schedule if norm_date(x['date']) == norm_date(target_date)]
        if not filtered:
            bot.edit_message_text(
                f"😕 <b>Нет расписания на завтра</b>\n\nДля группы {group} нет занятий на {target_date}.",
                message.chat.id, msg.message_id, parse_mode='HTML')
            return
        text = format_schedule(filtered, group, (wd + 1) % 7, "ЗАВТРА")

    else:
        date_wd = {}
        first = all_dates[0]
        first_wd = wd if norm_date(first) == norm_date(today_str) else ((wd + 1) % 7 if norm_date(first) == norm_date(tomorrow_str) else wd)
        for i, d in enumerate(all_dates): date_wd[d] = (first_wd + i) % 7

        days_ru = {0:"ПОНЕДЕЛЬНИК",1:"ВТОРНИК",2:"СРЕДА",3:"ЧЕТВЕРГ",4:"ПЯТНИЦА",5:"СУББОТА",6:"ВОСКРЕСЕНЬЕ"}
        dates_dict = {}
        for x in schedule: dates_dict.setdefault(x['date'], []).append(x)

        text = f"📚 <b>РАСПИСАНИЕ НА БЛИЖАЙШИЕ ДНИ</b>\n👥 <b>Группа {group}</b>\n══════════════════════\n"
        total = 0
        for d in all_dates:
            text += f"\n📅 <b>{d}</b> <i>({days_ru[date_wd[d]]})</i>\n──────────────────\n"
            for it in sorted(dates_dict[d], key=lambda x: int(x['lesson_num']) if x['lesson_num'].isdigit() else 0):
                total += 1
                text += f"<b>{it['lesson_num']} пара:</b>\n📖 <b>{it['subject']}</b>\n👨‍🏫 {it['teacher']}\n🚪 Каб.: {it['room']}\n"
                if it['lesson_num'].isdigit():
                    tt = get_lesson_time(int(it['lesson_num']), date_wd[d])
                    if tt: text += f"⏱️ {tt}\n"
                text += "\n"
        text += "══════════════════════\n"
        text += f"📊 <b>Всего пар:</b> {total}"

    try:
        if len(text) > 4096:
            for i in range(0, len(text), 4096):
                bot.send_message(message.chat.id, text[i:i+4096], parse_mode='HTML')
            try: bot.delete_message(message.chat.id, msg.message_id)
            except: pass
        else:
            bot.edit_message_text(text, message.chat.id, msg.message_id, parse_mode='HTML')
    except Exception as e:
        print(f"⚠️ Ошибка отправки: {e}")
        bot.send_message(message.chat.id, text[:4096], parse_mode='HTML')

# ---------- Запуск ----------
if __name__ == "__main__":
    print("\n" + "="*50)
    print("🚀 ЗАПУСК БОТА РАСПИСАНИЯ БТК")
    print("="*50)

    keep_alive()
    scheduler = start_scheduler()

    try:
        bot.remove_webhook()
        print("🧹 Webhook удалён")
        time.sleep(1)
        bot.delete_webhook(drop_pending_updates=True)
        print("🧹 Очередь обновлений очищена")
        time.sleep(1)
    except Exception as e:
        print(f"⚠️ Очистка webhook: {e}")

    print("✅ Бот готов!")
    print("📱 Найди бота в Telegram и отправь /start")
    print("="*50 + "\n")

    try:
        bot.polling(non_stop=True, interval=0)
    except Exception as e:
        print(f"❌ Ошибка запуска: {e}")
    finally:
        if 'scheduler' in locals():
            scheduler.shutdown()
