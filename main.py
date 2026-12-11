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

# ---------- ЖЁСТКАЯ ЗАЩИТА ОТ ДВОЙНОГО ЗАПУСКА ----------
import fcntl

def hard_single_instance():
    """Убивает любые попытки запустить второй экземпляр (в пределах контейнера)"""
    lock_file = '/tmp/bot.lock'
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, str(os.getpid()).encode())
            print("✅ Защита активна: это единственный экземпляр")
            return True
        except (IOError, OSError):
            print("❌ ОШИБКА: Бот уже запущен в другом процессе!")
            print("❌ Завершаю работу, чтобы избежать конфликта 409")
            sys.exit(1)
    except Exception as e:
        print(f"⚠️ Ошибка защиты: {e}")
        return False

hard_single_instance()
# ---------- КОНЕЦ ЗАЩИТЫ ----------

# Устанавливаем библиотеки
print("🔄 Проверка и установка библиотек...")
# Добавлен cloudscraper для обхода защиты сайта
packages = ['pytelegrambotapi', 'requests', 'beautifulsoup4', 'python-dotenv', 'flask', 'apscheduler', 'pandas', 'openpyxl', 'cloudscraper']
for package in packages:
    try:
        __import__(package.replace('-', '_'))
        print(f"✅ {package} уже установлен")
    except ImportError:
        print(f"📦 Устанавливаю {package}...")
        subprocess.check_call([sys.executable, '-m', 'pip', 'install', package])

# Импорты
import telebot
from dotenv import load_dotenv
from flask import Flask
from threading import Thread
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

print("✅ Все библиотеки загружены")

# ---------- Flask сервер для UptimeRobot ----------
app = Flask(__name__)

@app.route('/ping')
def ping():
    return "pong"

@app.route('/')
def home():
    return "Бот расписания БТК работает!"

def run():
    app.run(host='0.0.0.0', port=8080)

def keep_alive():
    t = Thread(target=run)
    t.daemon = True
    t.start()
    print("🌐 Flask-сервер запущен на порту 8080")

# ---------- Загружаем токен ----------
load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN')

if not BOT_TOKEN:
    print("❌ ОШИБКА: Не найден токен в файле .env")
    print("Создай файл .env и добавь строку: BOT_TOKEN=твой_токен")
    sys.exit(1)

bot = telebot.TeleBot(BOT_TOKEN)

# ---------- Твой Telegram ID ----------
YOUR_USER_ID = 1702505914

# ---------- НАСТРОЙКИ ----------
NOTIFICATIONS_ENABLED = True
subscribed_users = set()
subscribers_lock = Lock()

# ---------- База данных ----------
def init_db():
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS users
                     (user_id INTEGER PRIMARY KEY, 
                      group_name TEXT,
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
        print("💾 База данных инициализирована")
        load_previous_hash()
        load_subscribers()
    except Exception as e:
        print(f"❌ Ошибка при инициализации БД: {e}")

def load_previous_hash():
    global previous_schedule_hash
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute("SELECT hash_value FROM schedule_hash WHERE id = 1")
        result = c.fetchone()
        if result:
            previous_schedule_hash = result[0]
            print(f"📋 Загружен сохранённый хеш: {previous_schedule_hash[:8]}...")
        conn.close()
    except Exception as e:
        print(f"❌ Ошибка загрузки хеша: {e}")

def save_hash(hash_value):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute('''INSERT OR REPLACE INTO schedule_hash (id, hash_value, updated_at) 
                     VALUES (1, ?, CURRENT_TIMESTAMP)''', (hash_value,))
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
            subscribed_users = set([row[0] for row in rows])
        conn.close()
        print(f"📋 Загружено {len(subscribed_users)} подписчиков")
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
            if user_id in subscribed_users:
                subscribed_users.remove(user_id)
    except Exception as e:
        print(f"❌ Ошибка удаления подписчика: {e}")

def save_user_group(user_id, group_name):
    try:
        conn = sqlite3.connect('schedule.db')
        c = conn.cursor()
        c.execute('''INSERT OR REPLACE INTO users (user_id, group_name) 
                     VALUES (?, ?)''', (user_id, group_name))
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
        result = c.fetchone()
        conn.close()
        return result[0] if result else None
    except Exception as e:
        print(f"❌ Ошибка получения группы: {e}")
        return None

init_db()

# ---------- ПАРСИНГ РАСПИСАНИЯ ----------
def norm(s):
    """Нормализация строк для сравнения: без пробелов, тире, точек, в нижнем регистре"""
    return (s or '').strip().lower().replace(' ', '').replace('-', '').replace('.', '')

def norm_date(s):
    """Нормализация даты: убираем точки, тире, пробелы, приводим к нижнему регистру"""
    return (s or '').lower().replace('.', '').replace('-', '').replace(' ', '').strip()

def parse_bartc_schedule():
    """
    Парсер расписания Барановичского технологического колледжа.
    Использует cloudscraper для обхода защиты Cloudflare.
    """
    urls = [
        "https://bartc.by/index.php/ru/obuchayushchemusya/dnevnoe-otdelenie/tekushchee-raspisanie",
        "https://www.bartc.by/index.php/ru/obuchayushchemusya/dnevnoe-otdelenie/tekushchee-raspisanie",
    ]

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
        'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
        'Sec-Ch-Ua': '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
        'Sec-Ch-Ua-Mobile': '?0',
        'Sec-Ch-Ua-Platform': '"Windows"',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Upgrade-Insecure-Requests': '1',
    }

    # Попытка использовать cloudscraper для обхода Cloudflare
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False})
        use_scraper = True
        print("✅ Используем cloudscraper для обхода защит сайта")
    except ImportError:
        use_scraper = False
        print("⚠️ cloudscraper не установлен. Использую обычный requests. (Рекомендуется: pip install cloudscraper)")

    for url in urls:
        try:
            print(f"📡 Загрузка страницы: {url}")
            if use_scraper:
                r = scraper.get(url, headers=headers, timeout=20)
            else:
                r = requests.get(url, headers=headers, timeout=20)
            
            r.raise_for_status()
            r.encoding = r.apparent_encoding or r.encoding or 'utf-8'
            print(f"HTTP {r.status_code}, bytes={len(r.content)}, encoding={r.encoding}")

            # Проверка на страницу-заглушку Cloudflare
            if "Checking your browser before accessing" in r.text or ("cloudflare" in r.text.lower() and r.status_code == 403):
                print("❌ Обнаружена защита Cloudflare. Убедитесь, что cloudscraper установлен и работает.")
                continue

            soup = BeautifulSoup(r.text, 'html.parser')
            tables = soup.find_all('table')
            print(f"Найдено таблиц на странице: {len(tables)}")

            target_table = None
            for t in tables:
                headers_text = ' '.join(th.get_text(strip=True) for th in t.find_all('th'))
                if 'Дата' in headers_text and 'Группа' in headers_text and 'Пара' in headers_text:
                    target_table = t
                    break

            if not target_table:
                print(f"❌ Таблица с расписанием не найдена на {url}")
                if "Checking your browser" not in r.text:
                    print(f"DEBUG: Начало ответа сервера: {r.text[:500]}")
                continue

            tbody = target_table.find('tbody')
            rows = tbody.find_all('tr') if tbody else target_table.find_all('tr')[1:]

            schedule_data = []
            for row in rows:
                cells = row.find_all('td')
                if len(cells) >= 7:
                    lesson = {
                        'date': cells[0].get_text(strip=True),
                        'group': cells[1].get_text(strip=True),
                        'pair_number': cells[2].get_text(strip=True),
                        'subject': cells[3].get_text(strip=True),
                        'teacher': cells[4].get_text(strip=True),
                        'room': cells[5].get_text(strip=True),
                        'subgroup': cells[6].get_text(strip=True)
                    }
                    schedule_data.append(lesson)

            if schedule_data:
                groups_found = sorted(set(item['group'] for item in schedule_data))
                print(f"✅ Загружено {len(schedule_data)} записей с {url}")
                print(f"👥 Группы в расписании: {groups_found}")
                return schedule_data
            else:
                print(f"⚠️ Таблица найдена, но строк с данными нет на {url}")

        except Exception as e:
            print(f"⚠️ Ошибка при загрузке {url}: {e}")

    print("❌ Не удалось получить расписание ни по одному адресу")
    return None

def get_schedule_from_site(group_name):
    """
    Получает расписание для указанной группы с умным поиском
    """
    print(f"\n{'='*50}")
    print(f"🔍 ИЩУ РАСПИСАНИЕ для группы: {group_name}")
    print(f"{'='*50}")

    all_schedule = parse_bartc_schedule()

    if not all_schedule:
        print("❌ Не удалось получить расписание (сайт недоступен или заблокирован)")
        return []

    result = []
    target = norm(group_name)
    
    # 1. Точное совпадение после нормализации
    for item in all_schedule:
        if norm(item['group']) == target:
            result.append({
                'date': item['date'],
                'lesson_num': item['pair_number'],
                'subject': item['subject'],
                'teacher': item['teacher'],
                'room': item['room']
            })
            
    # 2. Если точного совпадения нет, ищем по вхождению цифр группы (например, "гр. 119" -> "119")
    if not result:
        target_digits = re.findall(r'\d+', target)
        if target_digits:
            target_main = target_digits[0] # Берем первую группу цифр
            for item in all_schedule:
                item_digits = re.findall(r'\d+', norm(item['group']))
                if item_digits and target_main in item_digits:
                    result.append({
                        'date': item['date'],
                        'lesson_num': item['pair_number'],
                        'subject': item['subject'],
                        'teacher': item['teacher'],
                        'room': item['room']
                    })

    result.sort(key=lambda x: (norm_date(x['date']), int(x['lesson_num']) if x['lesson_num'].isdigit() else 0))
    print(f"✅ Найдено {len(result)} занятий для группы {group_name}")
    return result

def get_all_groups_schedule():
    """Получает расписание для нескольких групп, чтобы проверить изменения"""
    all_schedule = parse_bartc_schedule()
    if not all_schedule:
        return []

    result = []
    for item in all_schedule:
        result.append({
            'date': item['date'],
            'group': item['group'],
            'lesson_num': item['pair_number'],
            'subject': item['subject'],
            'teacher': item['teacher'],
            'room': item['room']
        })

    return result

def get_schedule_hash():
    """Получает хеш текущего расписания для сравнения"""
    try:
        all_schedule = get_all_groups_schedule()
        schedule_str = json.dumps(all_schedule, sort_keys=True, ensure_ascii=False)
        return hashlib.md5(schedule_str.encode('utf-8')).hexdigest()
    except Exception as e:
        print(f"❌ Ошибка при создании хеша: {e}")
        return None

# ---------- ОСТАЛЬНОЙ КОД БОТА ----------
previous_schedule_hash = None

def notify_all_users():
    """Рассылает уведомления всем подписчикам"""
    with subscribers_lock:
        if not subscribed_users:
            print("📭 Нет подписчиков для уведомления")
            return
        users_to_notify = list(subscribed_users)

    message = (
        "🔔 <b>ОБНОВЛЕНИЕ РАСПИСАНИЯ!</b>\n\n"
        "На сайте колледжа появились изменения.\n"
        "Нажми 📚 Неделя, чтобы посмотреть обновлённое расписание.\n\n"
        f"📅 <i>{datetime.now().strftime('%d.%m.%Y %H:%M')}</i>"
    )

    success = 0
    failed = 0

    print(f"📨 Отправка уведомлений {len(users_to_notify)} подписчикам...")

    for user_id in users_to_notify:
        try:
            bot.send_message(user_id, message, parse_mode='HTML')
            success += 1
            time.sleep(0.05)
        except Exception as e:
            print(f"❌ Ошибка отправки пользователю {user_id}: {e}")
            if "Forbidden: bot was blocked by the user" in str(e):
                remove_subscriber(user_id)
                print(f"🗑️ Пользователь {user_id} удалён из подписчиков")
            failed += 1

    print(f"📨 Уведомления: {success} отправлено, {failed} ошибок")

def check_schedule_updates():
    """Проверяет обновления расписания"""
    global previous_schedule_hash

    print(f"\n{'='*50}")
    print(f"🔄 Проверка обновлений расписания ({datetime.now().strftime('%H:%M')})")

    try:
        current_hash = get_schedule_hash()

        if not current_hash:
            print("❌ Не удалось получить хеш")
            return

        if previous_schedule_hash and current_hash != previous_schedule_hash:
            print("✅ ИЗМЕНЕНИЯ ОБНАРУЖЕНЫ!")
            save_hash(current_hash)

            if NOTIFICATIONS_ENABLED:
                notify_all_users()
        else:
            print("ℹ️ Изменений нет")

        previous_schedule_hash = current_hash
        print(f"✅ Текущий хеш: {current_hash[:8]}...")

    except Exception as e:
        print(f"❌ Ошибка: {e}")

    print('='*50)

def start_scheduler():
    """Запускает планировщик проверки расписания"""
    scheduler = BackgroundScheduler()

    scheduler.add_job(
        check_schedule_updates,
        trigger=CronTrigger(minute='*/20', hour='9-20'),
        id='schedule_checker',
        replace_existing=True
    )

    scheduler.add_job(
        check_schedule_updates,
        trigger='date',
        id='initial_check'
    )

    scheduler.start()
    print("⏰ Планировщик проверки расписания запущен")
    print("⏰ Режим работы: каждые 20 минут с 9:00 до 20:00")
    print(f"👥 Уведомления будут приходить всем подписчикам")

    return scheduler

# ---------- РАСПИСАНИЕ ЗВОНКОВ ----------
def get_bell_schedule(day_of_week):
    days = {
        0: "ПОНЕДЕЛЬНИК", 1: "ВТОРНИК", 2: "СРЕДА", 3: "ЧЕТВЕРГ",
        4: "ПЯТНИЦА", 5: "СУББОТА", 6: "ВОСКРЕСЕНЬЕ"
    }
    day_name = days.get(day_of_week, "")

    mon_wed_fri = [
        ("1 пара", "8.00 – 8.45", "8.55 – 9.40"),
        ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
        ("3 пара", "12.20 – 13.05", "13.15 – 14.00"),
        ("4 пара", "14.10 – 14.55", "15.05 – 15.50"),
        ("5 пара", "16.00 – 16.45", "16.55 – 17.40"),
        ("6 пара", "17.50 – 18.35", "18.45 – 19.30")
    ]

    tuesday = [
        ("1 пара", "8.00 – 8.45", "8.55 – 9.40"),
        ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
        ("3 пара", "12.20 – 13.05", "13.15 – 14.00"),
        ("4 пара", "15.05 – 15.50", "16.00 – 16.45"),
        ("5 пара", "16.55 – 17.40", "17.50 – 18.35"),
        ("6 пара", "18.45 – 19.30", "19.40 – 20.25")
    ]

    thursday = [
        ("1 пара", "8.00 – 8.45", "8.55 – 9.40"),
        ("2 пара", "9.50 – 10.35", "11.00 – 11.45"),
        ("3 пара", "12.20 – 13.05", "13.15 – 14.00"),
        ("4 пара", "14.45 – 15.30", "15.40 – 16.25"),
        ("5 пара", "16.35 – 17.20", "17.30 – 18.15"),
        ("6 пара", "18.25 – 19.10", "19.20 – 20.05")
    ]

    saturday = [
        ("1 пара", "8.00 – 8.45", "8.55 – 9.40"),
        ("2 пара", "9.50 – 10.35", "10.45 – 11.30"),
        ("3 пара", "11.50 – 12.35", "12.40 – 13.25"),
        ("4 пара", "13.35 – 14.20", "14.30 – 15.15"),
        ("5 пара", "15.25 – 16.10", "16.20 – 17.05")
    ]

    if day_of_week in [0, 2, 4]:
        schedule = mon_wed_fri
        special = ""
    elif day_of_week == 1:
        schedule = tuesday
        special = "\n⏰ <b>Классный час:</b> 14.10 – 14.55\n"
    elif day_of_week == 3:
        schedule = thursday
        special = "\n⏰ <b>Часы информации:</b> 14.10 – 14.35\n"
    elif day_of_week == 5:
        schedule = saturday
        special = ""
    else:
        return "🎉 Воскресенье - выходной день!"

    text = f"🔔 <b>РАСПИСАНИЕ ЗВОНКОВ</b>\n📅 <b>{day_name}</b>\n══════════════════════\n\n"

    for lesson, first, second in schedule:
        text += f"<b>{lesson}:</b>\n  ⏱️ <b>{first}</b> (1 подгруппа)\n  ⏱️ <b>{second}</b> (2 подгруппа)\n\n"

    text += special + "══════════════════════"
    return text

def get_lesson_time(lesson_num, day_of_week):
    mon_wed_fri = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00",
                   4: "14.10 – 15.50", 5: "16.00 – 17.40", 6: "17.50 – 19.30"}
    tuesday = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00",
               4: "15.05 – 16.45", 5: "16.55 – 18.35", 6: "18.45 – 20.25"}
    thursday = {1: "8.00 – 9.40", 2: "9.50 – 11.45", 3: "12.20 – 14.00",
                4: "14.45 – 16.25", 5: "16.35 – 18.15", 6: "18.25 – 20.05"}
    saturday = {1: "8.00 – 9.40", 2: "9.50 – 11.30", 3: "11.50 – 13.25",
                4: "13.35 – 15.15", 5: "15.25 – 17.05"}

    if day_of_week in [0, 2, 4]:
        return mon_wed_fri.get(lesson_num)
    elif day_of_week == 1:
        return tuesday.get(lesson_num)
    elif day_of_week == 3:
        return thursday.get(lesson_num)
    elif day_of_week == 5:
        return saturday.get(lesson_num)
    return None

def format_schedule_with_day(schedule, group_name, target_day, period_name):
    if not schedule:
        return f"😕 Нет расписания для группы {group_name}"

    days_ru = {
        0: "ПОНЕДЕЛЬНИК",
        1: "ВТОРНИК", 
        2: "СРЕДА",
        3: "ЧЕТВЕРГ",
        4: "ПЯТНИЦА",
        5: "СУББОТА",
        6: "ВОСКРЕСЕНЬЕ"
    }

    text = f"📚 <b>РАСПИСАНИЕ {period_name}</b>\n"
    text += f"👥 <b>Группа {group_name}</b>\n"
    if period_name in ["СЕГОДНЯ", "ЗАВТРА"]:
        text += f"📅 <b>{days_ru[target_day]}</b>\n"
    text += "══════════════════════\n"

    dates = {}
    for item in schedule:
        if item['date'] not in dates:
            dates[item['date']] = []
        dates[item['date']].append(item)

    total_count = 0

    for date in sorted(dates.keys()):
        text += f"\n📅 <b>{date}</b>\n"
        text += "──────────────────\n"
        sorted_items = sorted(dates[date], key=lambda x: int(x['lesson_num']) if x['lesson_num'].isdigit() else 0)

        for item in sorted_items:
            total_count += 1
            text += f"<b>{item['lesson_num']} пара:</b>\n"
            text += f"📖 <b>{item['subject']}</b>\n"
            text += f"👨‍🏫 {item['teacher']}\n"
            text += f"🚪 Кабинет: {item['room']}\n"

            if item['lesson_num'].isdigit():
                lesson_time = get_lesson_time(int(item['lesson_num']), target_day)
                if lesson_time:
                    text += f"⏱️ {lesson_time}\n"

            text += "\n"

    text += "══════════════════════\n"
    text += f"📊 <b>Всего пар:</b> {total_count}"

    return text

# ---------- КОМАНДЫ БОТА ----------
def show_subscription_menu(message):
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn1 = telebot.types.InlineKeyboardButton("✅ Подписаться", callback_data='subscribe')
    btn2 = telebot.types.InlineKeyboardButton("❌ Отписаться", callback_data='unsubscribe')
    btn3 = telebot.types.InlineKeyboardButton("📊 Статус", callback_data='status')
    markup.add(btn1, btn2, btn3)

    with subscribers_lock:
        status = "✅ Подписан" if message.chat.id in subscribed_users else "❌ Не подписан"

    bot.send_message(
        message.chat.id,
        f"📢 <b>Управление подпиской</b>\n\n"
        f"Текущий статус: {status}\n\n"
        f"🔔 При изменении расписания ты будешь получать уведомление.",
        parse_mode='HTML',
        reply_markup=markup
    )

@bot.message_handler(commands=['start'])
def start(message):
    markup = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add('📅 Сегодня', '📆 Завтра', '📚 Неделя')
    markup.add('🔔 Звонки', 'ℹ️ Помощь', '📢 Подписка')

    welcome_text = (
        "👋 <b>Привет! Я бот расписания БТК</b>\n\n"
        "📌 <b>Что я умею:</b>\n"
        "• Показывать расписание занятий\n"
        "• Показывать расписание звонков\n"
        "• Сохранять твою группу\n"
        "• Уведомлять об изменениях в расписании (кнопка 📢 Подписка)\n\n"
        "📝 <b>Как пользоваться:</b>\n"
        "1. Отправь номер группы (например, 119)\n"
        "2. Нажимай кнопки для просмотра\n\n"
        "🎯 <b>Кнопки:</b>\n"
        "📅 Сегодня - расписание на сегодня\n"
        "📆 Завтра - расписание на завтра\n"
        "📚 Неделя - всё расписание\n"
        "🔔 Звонки - расписание звонков\n"
        "📢 Подписка - уведомления об изменениях"
    )

    bot.send_message(
        message.chat.id,
        welcome_text,
        parse_mode='HTML',
        reply_markup=markup
    )

@bot.message_handler(commands=['subscribe'])
def subscribe(message):
    user_id = message.chat.id

    with subscribers_lock:
        if user_id in subscribed_users:
            bot.send_message(user_id, "ℹ️ Ты уже подписан на уведомления!", parse_mode='HTML')
            return

    save_subscriber(user_id)
    bot.send_message(user_id, "✅ <b>Ты подписан на уведомления!</b>\n\nЯ буду присылать сообщение, когда расписание обновится.\n", parse_mode='HTML')

@bot.message_handler(commands=['unsubscribe'])
def unsubscribe(message):
    user_id = message.chat.id

    with subscribers_lock:
        if user_id not in subscribed_users:
            bot.send_message(user_id, "ℹ️ Ты не подписан на уведомления.", parse_mode='HTML')
            return

    remove_subscriber(user_id)
    bot.send_message(user_id, "❌ <b>Ты отписан от уведомлений.</b>\n\nЕсли захочешь снова подписаться, нажми /subscribe", parse_mode='HTML')

@bot.message_handler(commands=['stats'])
def stats(message):
    if message.chat.id != YOUR_USER_ID:
        bot.send_message(message.chat.id, "❌ Эта команда только для администратора")
        return

    with subscribers_lock:
        count = len(subscribed_users)

    bot.send_message(
        message.chat.id,
        f"📊 <b>Статистика</b>\n\n👥 Подписчиков: {count}\n🔔 Уведомления: {'ВКЛЮЧЕНЫ' if NOTIFICATIONS_ENABLED else 'ВЫКЛЮЧЕНЫ'}",
        parse_mode='HTML'
    )

@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    user_id = call.message.chat.id

    if call.data == 'subscribe':
        with subscribers_lock:
            if user_id in subscribed_users:
                bot.answer_callback_query(call.id, "✅ Ты уже подписан!")
                return
            subscribed_users.add(user_id)
        save_subscriber(user_id)
        bot.answer_callback_query(call.id, "✅ Ты подписан!")

    elif call.data == 'unsubscribe':
        with subscribers_lock:
            if user_id not in subscribed_users:
                bot.answer_callback_query(call.id, "❌ Ты не подписан")
                return
            subscribed_users.remove(user_id)
        remove_subscriber(user_id)
        bot.answer_callback_query(call.id, "❌ Ты отписался")

    elif call.data == 'status':
        with subscribers_lock:
            status = "✅ Подписан" if user_id in subscribed_users else "❌ Не подписан"
        bot.answer_callback_query(call.id, status)

    with subscribers_lock:
        status = "✅ Подписан" if user_id in subscribed_users else "❌ Не подписан"

    try:
        bot.edit_message_text(
            f"📢 <b>Управление подпиской</b>\n\nТекущий статус: {status}\n\n🔔 При изменении расписания ты будешь получать уведомление.",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='HTML',
            reply_markup=call.message.reply_markup
        )
    except:
        pass

@bot.message_handler(func=lambda message: True)
def handle_message(message):
    text = message.text
    user_id = message.chat.id

    if text == '📅 Сегодня':
        show_schedule(message, 'today')
    elif text == '📆 Завтра':
        show_schedule(message, 'tomorrow')
    elif text == '📚 Неделя':
        show_schedule(message, 'week')
    elif text == '🔔 Звонки':
        show_bell_schedule(message)
    elif text == 'ℹ️ Помощь':
        show_help(message)
    elif text == '📢 Подписка':
        show_subscription_menu(message)
    else:
        group_name = (text or '').strip()
        if not group_name:
            bot.send_message(user_id, "❌ Отправь номер группы (например, 119)")
            return
        if save_user_group(user_id, group_name):
            bot.send_message(
                user_id,
                f"✅ <b>Группа {group_name} сохранена!</b>\n\nТеперь нажимай кнопки для просмотра расписания",
                parse_mode='HTML'
            )
        else:
            bot.send_message(user_id, "❌ Ошибка при сохранении группы")

def show_bell_schedule(message):
    today = datetime.now().weekday()
    bell_text = get_bell_schedule(today)
    tomorrow = (today + 1) % 7
    tomorrow_name = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"][tomorrow]
    full_text = f"{bell_text}\n\n📌 <b>Завтра ({tomorrow_name}):</b>\nИспользуй кнопку 📆 Завтра для расписания занятий"
    bot.send_message(message.chat.id, full_text, parse_mode='HTML')

def show_help(message):
    help_text = (
        "ℹ️ <b>ПОМОЩЬ ПО БОТУ</b>\n\n"
        "📌 <b>Основные команды:</b>\n"
        "• <b>Отправь номер группы</b> - сохранить группу\n"
        "• <b>📅 Сегодня</b> - расписание на сегодня\n"
        "• <b>📆 Завтра</b> - расписание на завтра\n"
        "• <b>📚 Неделя</b> - всё расписание\n"
        "• <b>🔔 Звонки</b> - расписание звонков\n"
        "• <b>📢 Подписка</b> - уведомления об изменениях\n"
        "• <b>/subscribe</b> - подписаться\n"
        "• <b>/unsubscribe</b> - отписаться\n\n"
        "❓ <b>Если бот не отвечает:</b>\n"
        "• Проверь, сохранена ли группа\n"
        "• Попробуй нажать /start\n"
        "• Напиши позже, если сайт колледжа недоступен\n\n"
        "🛠️ <b>Разработчик:</b> Михась"
    )
    bot.send_message(message.chat.id, help_text, parse_mode='HTML')

def show_schedule(message, period):
    os.environ['TZ'] = 'Europe/Minsk'
    try:
        time.tzset()
    except:
        pass

    group = (get_user_group(message.chat.id) or '').strip()

    if not group:
        bot.send_message(message.chat.id, "❌ Сначала отправь номер группы (например, 119)")
        return

    msg = bot.send_message(message.chat.id, f"🔍 <b>Ищу расписание для группы {group}...</b>", parse_mode='HTML')

    schedule = get_schedule_from_site(group)

    if schedule:
        print(f"\n{'='*50}")
        print(f"📊 ВСЕГО НАЙДЕНО: {len(schedule)} занятий для группы {group}")

        all_dates = sorted(set([item['date'] for item in schedule]))
        print(f"📅 Даты в расписании: {all_dates}")

        now = datetime.now()

        months_ru = {
            1: 'янв', 2: 'фев', 3: 'март', 4: 'апр', 5: 'мая', 6: 'июн',
            7: 'июл', 8: 'авг', 9: 'сен', 10: 'окт', 11: 'ноя', 12: 'дек'
        }

        today_str = f"{now.day:02d}-{months_ru[now.month]}"
        tomorrow_str = f"{(now + timedelta(days=1)).day:02d}-{months_ru[(now + timedelta(days=1)).month]}"

        print(f"📅 Сегодня (ищем): {today_str}")
        print(f"📅 Завтра (ищем): {tomorrow_str}")

        today_weekday = now.weekday()

        if period == 'today':
            target_day = today_weekday
            period_name = "СЕГОДНЯ"
            target_date = today_str

            print(f"🔍 Ищем дату: {target_date}")

            filtered_schedule = []
            for item in schedule:
                # Используем улучшенную нормализацию для надёжного сравнения дат
                if norm_date(item['date']) == norm_date(target_date):
                    filtered_schedule.append(item)

            print(f"✅ Найдено сегодня: {len(filtered_schedule)}")

            if not filtered_schedule:
                dates_list = "\n".join(all_dates[:10])
                bot.edit_message_text(
                    f"😕 <b>Нет расписания на сегодня</b>\n\n"
                    f"Для группы {group} не найдено занятий на {target_date}.\n\n"
                    f"📅 <b>Доступные даты:</b>\n{dates_list}\n\n"
                    f"Попробуй посмотреть всё расписание (📚 Неделя)",
                    message.chat.id,
                    msg.message_id,
                    parse_mode='HTML'
                )
                return

            text = format_schedule_with_day(filtered_schedule, group, target_day, period_name)

        elif period == 'tomorrow':
            target_day = (today_weekday + 1) % 7
            period_name = "ЗАВТРА"
            target_date = tomorrow_str

            print(f"🔍 Ищем дату: {target_date}")

            filtered_schedule = []
            for item in schedule:
                if norm_date(item['date']) == norm_date(target_date):
                    filtered_schedule.append(item)

            print(f"✅ Найдено завтра: {len(filtered_schedule)}")

            if not filtered_schedule:
                bot.edit_message_text(
                    f"😕 <b>Нет расписания на завтра</b>\n\n"
                    f"Для группы {group} не найдено занятий на {target_date}.\n\n"
                    f"Попробуй посмотреть всё расписание (📚 Неделя)",
                    message.chat.id,
                    msg.message_id,
                    parse_mode='HTML'
                )
                return

            text = format_schedule_with_day(filtered_schedule, group, target_day, period_name)

        else:
            period_name = "НА БЛИЖАЙШИЕ ДНИ"

            date_weekday = {}
            first_date = all_dates[0]
            try:
                if norm_date(first_date) == norm_date(today_str):
                    first_weekday = today_weekday
                elif norm_date(first_date) == norm_date(tomorrow_str):
                    first_weekday = (today_weekday + 1) % 7
                else:
                    first_weekday = today_weekday
            except:
                first_weekday = today_weekday

            for i, date in enumerate(all_dates):
                date_weekday[date] = (first_weekday + i) % 7

            dates_dict = {}
            for item in schedule:
                if item['date'] not in dates_dict:
                    dates_dict[item['date']] = []
                dates_dict[item['date']].append(item)

            text = f"📚 <b>РАСПИСАНИЕ {period_name}</b>\n"
            text += f"👥 <b>Группа {group}</b>\n"
            text += "══════════════════════\n"

            total_count = 0
            days_ru = {0: "ПОНЕДЕЛЬНИК", 1: "ВТОРНИК", 2: "СРЕДА", 3: "ЧЕТВЕРГ",
                       4: "ПЯТНИЦА", 5: "СУББОТА", 6: "ВОСКРЕСЕНЬЕ"}

            for date in all_dates:
                if date in dates_dict:
                    text += f"\n📅 <b>{date}</b> <i>({days_ru[date_weekday[date]]})</i>\n"
                    text += "──────────────────\n"

                    sorted_items = sorted(dates_dict[date], key=lambda x: int(x['lesson_num']) if x['lesson_num'].isdigit() else 0)

                    for item in sorted_items:
                        total_count += 1
                        text += f"<b>{item['lesson_num']} пара:</b>\n"
                        text += f"📖 <b>{item['subject']}</b>\n"
                        text += f"👨‍🏫 {item['teacher']}\n"
                        text += f"🚪 Кабинет: {item['room']}\n"

                        if item['lesson_num'].isdigit():
                            lesson_time = get_lesson_time(int(item['lesson_num']), date_weekday[date])
                            if lesson_time:
                                text += f"⏱️ {lesson_time}\n"

                        text += "\n"

            text += "══════════════════════\n"
            text += f"📊 <b>Всего пар:</b> {total_count}"

        try:
            bot.edit_message_text(text, message.chat.id, msg.message_id, parse_mode='HTML')
        except Exception as e:
            print(f"Ошибка при редактировании: {e}")
            if len(text) > 4096:
                for i in range(0, len(text), 4096):
                    bot.send_message(message.chat.id, text[i:i+4096], parse_mode='HTML')
            else:
                bot.send_message(message.chat.id, text, parse_mode='HTML')
    else:
        bot.edit_message_text(
            "😕 <b>Не удалось найти расписание.</b>\n\n"
            "Проверь номер группы или попробуй позже.\n"
            "Возможно, сайт колледжа временно недоступен или защищён Cloudflare.",
            message.chat.id,
            msg.message_id,
            parse_mode='HTML'
        )

# ---------- ЗАПУСК ----------
if __name__ == "__main__":
    print("\n" + "="*50)
    print("🚀 ЗАПУСК БОТА РАСПИСАНИЯ БТК")
    print("="*50)

    keep_alive()
    scheduler = start_scheduler()

    try:
        bot.remove_webhook()
        print("🧹 Webhook удалён (если был)")
        time.sleep(1)
        bot.delete_webhook(drop_pending_updates=True)
        print("🧹 Очередь обновлений очищена")
        time.sleep(1)
    except Exception as e:
        print(f"⚠️ Не удалось очистить webhook/обновления: {e}")

    print("✅ Бот готов к работе!")
    print("📱 Найди своего бота в Telegram и отправь /start")
    print("="*50 + "\n")

    try:
        bot.polling(non_stop=True, interval=0)
    except Exception as e:
        print(f"❌ Ошибка при запуске бота: {e}")
    finally:
        if 'scheduler' in locals():
            scheduler.shutdown()
