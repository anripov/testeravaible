import asyncio
import logging
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
import sqlite3
from datetime import datetime
import os
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# Загрузка переменных окружения
load_dotenv()

# Конфигурация
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_USERNAME = "@anripov"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PAYMENT_LINK = "https://pay.cloudtips.ru/p/b0abe0b0"
SUBSCRIPTION_PRICE = 200  # рублей
SUBSCRIPTION_DAYS = 30  # дней

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Инициализация бота
bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()
dp.include_router(router)

# Состояния FSM
class UserStates(StatesGroup):
    waiting_for_support_message = State()

class AdminStates(StatesGroup):
    waiting_for_config = State()

# Инициализация базы данных
def init_db():
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            registration_date TEXT,
            vpn_config TEXT,
            status TEXT DEFAULT 'new',
            payment_comment TEXT,
            payment_confirmed INTEGER DEFAULT 0,
            last_connection TEXT,
            subscription_end TEXT
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            request_time TEXT,
            status TEXT,
            FOREIGN KEY (user_id) REFERENCES users(user_id)
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            config_text TEXT NOT NULL,
            is_used INTEGER DEFAULT 0,
            assigned_user_id INTEGER,
            assigned_date TEXT,
            created_date TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    conn.commit()
    conn.close()

# Функции работы с БД
def add_user(user_id: int, username: str, first_name: str):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    cursor.execute('SELECT user_id FROM users WHERE user_id = ?', (user_id,))
    if cursor.fetchone() is None:
        cursor.execute('''
            INSERT INTO users (user_id, username, first_name, registration_date)
            VALUES (?, ?, ?, ?)
        ''', (user_id, username, first_name, datetime.now().isoformat()))
        conn.commit()
    
    conn.close()

def get_user(user_id: int):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM users WHERE user_id = ?', (user_id,))
    user = cursor.fetchone()
    conn.close()
    return user

def update_user_config(user_id: int, vpn_config: str):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET vpn_config = ?, status = "active" WHERE user_id = ?', (vpn_config, user_id))
    conn.commit()
    conn.close()

def assign_free_config_to_user(user_id: int):
    """
    Находит новый свободный конфиг, затем полностью удаляет старый конфиг пользователя (если есть),
    и назначает новый. Выполняет все операции в одной транзакции.
    """
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    try:
        # 1. СНАЧАЛА найти новый свободный конфиг
        cursor.execute('SELECT id, config_text FROM configs WHERE is_used = 0 LIMIT 1')
        new_config = cursor.fetchone()

        if not new_config:
            logger.warning("Нет свободных конфигов для выдачи.")
            conn.close()
            return None
        
        config_id, config_text = new_config

        # 2. ПОТОМ найти и ПОЛНОСТЬЮ УДАЛИТЬ старый конфиг пользователя
        cursor.execute('SELECT vpn_config FROM users WHERE user_id = ?', (user_id,))
        user_data = cursor.fetchone()
        if user_data and user_data[0]:
            old_config_text = user_data[0]
            logger.info(f"Удаление старого конфига для пользователя {user_id}.")
            cursor.execute(
                'DELETE FROM configs WHERE config_text = ?',
                (old_config_text,)
            )

        # 3. НАКОНЕЦ, назначить новый конфиг, который мы нашли в шаге 1
        from datetime import timedelta
        subscription_end = (datetime.now() + timedelta(days=SUBSCRIPTION_DAYS)).isoformat()

        # 3a. Обновить профиль пользователя новым конфигом
        cursor.execute(
            'UPDATE users SET vpn_config = ?, status = "active", subscription_end = ? WHERE user_id = ?',
            (config_text, subscription_end, user_id)
        )

        # 3b. Пометить новый конфиг как использованный
        cursor.execute(
            'UPDATE configs SET is_used = 1, assigned_user_id = ?, assigned_date = ? WHERE id = ?',
            (user_id, datetime.now().isoformat(), config_id)
        )

        conn.commit()
        logger.info(f"Пользователю {user_id} выдан новый конфиг #{config_id}.")
        return config_text

    except Exception as e:
        logger.error(f"Ошибка при выдаче конфига пользователю {user_id}: {e}")
        conn.rollback()
        return None
    finally:
        conn.close()

def get_subscription_days_left(user_id: int):
    """Возвращает количество дней до окончания подписки"""
    user = get_user(user_id)
    if user and user[9]:  # subscription_end
        try:
            sub_end = datetime.fromisoformat(user[9])
            days_left = (sub_end - datetime.now()).days
            return max(0, days_left)
        except:
            return None
    return None

def check_and_expire_subscriptions():
    """Проверяет и деактивирует истекшие подписки"""
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    # Находим всех активных пользователей с истекшей подпиской
    cursor.execute('''
        SELECT user_id, subscription_end FROM users 
        WHERE status = "active" AND subscription_end IS NOT NULL
    ''')
    
    users = cursor.fetchall()
    
    for user_id, sub_end in users:
        try:
            sub_end_date = datetime.fromisoformat(sub_end)
            if datetime.now() > sub_end_date:
                # Подписка истекла
                cursor.execute('''
                    UPDATE users 
                    SET status = "expired", vpn_config = NULL, subscription_end = NULL
                    WHERE user_id = ?
                ''', (user_id,))
                logger.info(f"Подписка истекла для пользователя {user_id}")
        except:
            pass
    
    conn.commit()
    conn.close()

def reject_request(user_id: int):
    """Отклоняет заявку пользователя"""
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET status = "rejected", payment_confirmed = 0 WHERE user_id = ?', (user_id,))
    cursor.execute('UPDATE requests SET status = "rejected" WHERE user_id = ? AND status = "pending"', (user_id,))
    conn.commit()
    conn.close()

def update_user_status(user_id: int, status: str):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET status = ? WHERE user_id = ?', (status, user_id))
    conn.commit()
    conn.close()

def set_payment_confirmed(user_id: int):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('UPDATE users SET payment_confirmed = 1, status = "payment_confirmed" WHERE user_id = ?', (user_id,))
    conn.commit()
    conn.close()

def add_request(user_id: int):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('INSERT INTO requests (user_id, request_time, status) VALUES (?, ?, ?)',
                   (user_id, datetime.now().isoformat(), 'pending'))
    conn.commit()
    conn.close()

def get_pending_requests():
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('''
        SELECT u.user_id, u.username, u.first_name, u.status, r.request_time 
        FROM users u 
        LEFT JOIN requests r ON u.user_id = r.user_id 
        WHERE u.status IN ("pending", "payment_confirmed")
        ORDER BY r.request_time DESC
    ''')
    requests = cursor.fetchall()
    conn.close()
    return requests

def add_config_to_pool(config_text: str):
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('INSERT INTO configs (config_text) VALUES (?)', (config_text,))
    conn.commit()
    conn.close()

def get_free_config():
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, config_text FROM configs WHERE is_used = 0 LIMIT 1')
    config = cursor.fetchone()
    conn.close()
    return config

def get_config_stats():
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM configs WHERE is_used = 0')
    free_count = cursor.fetchone()[0]
    cursor.execute('SELECT COUNT(*) FROM configs WHERE is_used = 1')
    used_count = cursor.fetchone()[0]
    conn.close()
    return free_count, used_count

def get_all_users():
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM users')
    users = cursor.fetchall()
    conn.close()
    return users

def get_filtered_users(filter_type='all'):
    """Получает пользователей с учетом фильтра
    filter_type: 'all', 'with_sub' (с подпиской), 'no_sub' (без подписки)
    """
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    if filter_type == 'with_sub':
        cursor.execute('SELECT * FROM users WHERE status = "active" AND subscription_end IS NOT NULL')
    elif filter_type == 'no_sub':
        cursor.execute('SELECT * FROM users WHERE status != "active" OR subscription_end IS NULL')
    else:
        cursor.execute('SELECT * FROM users')
    
    users = cursor.fetchall()
    conn.close()
    return users

def get_all_configs():
    """Получает все конфиги из пула"""
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, config_text, is_used, assigned_user_id, assigned_date, created_date FROM configs ORDER BY created_date DESC')
    configs = cursor.fetchall()
    conn.close()
    return configs

def delete_config(config_id: int):
    """
    Удаляет конфиг из пула по ID, деактивирует подписку у связанного пользователя
    и возвращает ID этого пользователя для уведомления.
    Возвращает: (bool: success, int|None: user_id_to_notify)
    """
    conn = sqlite3.connect('vpn_bot.db')
    cursor = conn.cursor()
    
    # 1. Найти пользователя, которому назначен этот конфиг
    cursor.execute('SELECT assigned_user_id FROM configs WHERE id = ?', (config_id,))
    result = cursor.fetchone()
    
    user_id_to_notify = None
    if result and result[0]:
        user_id_to_notify = result[0]
    
    # 2. Если пользователь найден, деактивировать его подписку
    if user_id_to_notify:
        logger.info(f"Удаление конфига #{config_id}. Деактивация подписки для пользователя {user_id_to_notify}.")
        cursor.execute('''
            UPDATE users
            SET vpn_config = NULL, status = 'expired', subscription_end = NULL
            WHERE user_id = ?
        ''', (user_id_to_notify,))
    
    # 3. Удалить сам конфиг из пула
    cursor.execute('DELETE FROM configs WHERE id = ?', (config_id,))
    conn.commit()
    
    success = cursor.rowcount > 0
    conn.close()
    
    return success, user_id_to_notify


# Клавиатуры
def get_main_keyboard(has_config=False):
    if has_config:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Мой конфиг", callback_data="my_config")],
            [InlineKeyboardButton(text="🔄 Купить новую подписку", callback_data="renew_subscription")],
            [InlineKeyboardButton(text="📊 Моя подписка", callback_data="my_subscription")],
            [InlineKeyboardButton(text="📱 Инструкция", callback_data="instructions")],
            [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")]
        ])
    else:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Подключить VPN", callback_data="request_vpn")],
            [InlineKeyboardButton(text="📱 Инструкция", callback_data="instructions")],
            [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")]
        ])
    return keyboard

def get_back_keyboard():
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
    ])
    return keyboard

def get_users_pagination_keyboard(page=0, total_pages=1, filter_type='all'):
    """Создает клавиатуру с пагинацией и фильтрами для списка пользователей"""
    keyboard = []
    
    # Кнопки фильтров
    filter_row = []
    if filter_type == 'all':
        filter_row.append(InlineKeyboardButton(text="✅ Все", callback_data=f"users_filter_all_{page}"))
    else:
        filter_row.append(InlineKeyboardButton(text="Все", callback_data=f"users_filter_all_0"))
    
    if filter_type == 'with_sub':
        filter_row.append(InlineKeyboardButton(text="✅ С подпиской", callback_data=f"users_filter_with_sub_{page}"))
    else:
        filter_row.append(InlineKeyboardButton(text="С подпиской", callback_data=f"users_filter_with_sub_0"))
    
    if filter_type == 'no_sub':
        filter_row.append(InlineKeyboardButton(text="✅ Без подписки", callback_data=f"users_filter_no_sub_{page}"))
    else:
        filter_row.append(InlineKeyboardButton(text="Без подписки", callback_data=f"users_filter_no_sub_0"))
    
    keyboard.append(filter_row)
    
    # Кнопки пагинации
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"users_page_{filter_type}_{page-1}"))
        
        nav_row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="users_page_info"))
        
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"users_page_{filter_type}_{page+1}"))
        
        keyboard.append(nav_row)
    
    return InlineKeyboardMarkup(inline_keyboard=keyboard)

def get_configs_pagination_keyboard(page=0, total_pages=1, configs_on_page=[]):
    """Создает клавиатуру с пагинацией и кнопками удаления для конфигов"""
    keyboard = []
    
    # Кнопки удаления для каждого конфига на странице
    for config in configs_on_page:
        config_id = config[0]
        is_used = config[2]
        status = "🟢 Свободен" if not is_used else "🔴 Занят"
        keyboard.append([InlineKeyboardButton(
            text=f"🗑 Удалить #{config_id} ({status})",
            callback_data=f"delconfig_{config_id}_{page}"
        )])
    
    # Кнопки пагинации
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"configs_page_{page-1}"))
        
        nav_row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="configs_page_info"))
        
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"configs_page_{page+1}"))
        
        keyboard.append(nav_row)
    
    return InlineKeyboardMarkup(inline_keyboard=keyboard)

def get_payment_keyboard():
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Перейти к оплате", url=PAYMENT_LINK)],
        [InlineKeyboardButton(text="✅ Я оплатил", callback_data="paid")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
    ])
    return keyboard

def get_platform_keyboard():
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Android", callback_data="platform_android")],
        [InlineKeyboardButton(text="🍎 iOS", callback_data="platform_ios")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
    ])
    return keyboard

async def show_users_page(message_or_callback, page=0, filter_type='all', is_new=False):
    """Показывает страницу со списком пользователей"""
    USERS_PER_PAGE = 10
    
    # Получаем отфильтрованных пользователей
    all_users = get_filtered_users(filter_type)
    total_users = len(all_users)
    total_pages = max(1, (total_users + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
    
    # Корректируем номер страницы
    page = max(0, min(page, total_pages - 1))
    
    # Получаем пользователей для текущей страницы
    start_idx = page * USERS_PER_PAGE
    end_idx = min(start_idx + USERS_PER_PAGE, total_users)
    page_users = all_users[start_idx:end_idx]
    
    # Формируем текст заголовка с фильтром
    filter_names = {
        'all': 'Все пользователи',
        'with_sub': 'С подпиской',
        'no_sub': 'Без подписки'
    }
    
    users_text = f"👥 <b>{filter_names.get(filter_type, 'Все пользователи')}</b>\n"
    users_text += f"Всего: {total_users} | Страница {page+1}/{total_pages}\n\n"
    
    if not page_users:
        users_text += "Нет пользователей для отображения."
    else:
        for user in page_users:
            status_emoji = "✅" if user[5] == "active" else "⏳" if user[5] in ["pending", "payment_confirmed"] else "➖"
            
            # Показываем дату окончания подписки для активных
            if user[5] == "active" and user[9]:  # subscription_end
                try:
                    sub_end = datetime.fromisoformat(user[9])
                    days_left = (sub_end - datetime.now()).days
                    days_info = f" (осталось {days_left} дн.)" if days_left >= 0 else " (истекла)"
                except:
                    days_info = ""
            else:
                days_info = ""
            
            users_text += f"{status_emoji} {user[2]} (@{user[1]}) - ID: {user[0]} - {user[5]}{days_info}\n"
    
    keyboard = get_users_pagination_keyboard(page, total_pages, filter_type)
    
    if is_new:
        await message_or_callback.answer(users_text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await message_or_callback.message.edit_text(users_text, reply_markup=keyboard, parse_mode="HTML")
        await message_or_callback.answer()

async def show_configs_page(message_or_callback, page=0, is_new=False):
    """Показывает страницу со списком конфигов"""
    CONFIGS_PER_PAGE = 5
    
    # Получаем все конфиги
    all_configs = get_all_configs()
    total_configs = len(all_configs)
    total_pages = max(1, (total_configs + CONFIGS_PER_PAGE - 1) // CONFIGS_PER_PAGE)
    
    # Корректируем номер страницы
    page = max(0, min(page, total_pages - 1))
    
    # Получаем конфиги для текущей страницы
    start_idx = page * CONFIGS_PER_PAGE
    end_idx = min(start_idx + CONFIGS_PER_PAGE, total_configs)
    page_configs = all_configs[start_idx:end_idx]
    
    free_count, used_count = get_config_stats()
    
    configs_text = f"📦 <b>Список конфигов</b>\n"
    configs_text += f"Свободных: {free_count} | Занятых: {used_count} | Всего: {total_configs}\n"
    configs_text += f"Страница {page+1}/{total_pages}\n\n"
    
    if not page_configs:
        configs_text += "Нет конфигов для отображения.\n\n"
        configs_text += "Используйте /addconfig чтобы добавить конфиги."
    else:
        for config in page_configs:
            config_id, config_text, is_used, assigned_user_id, assigned_date, created_date = config
            
            status = "🟢 Свободен" if not is_used else "🔴 Занят"
            
            # Обрезаем конфиг для отображения
            config_preview = config_text[:30] + "..." if len(config_text) > 30 else config_text
            
            configs_text += f"<b>ID #{config_id}</b> {status}\n"
            configs_text += f"Конфиг: <code>{config_preview}</code>\n"
            
            if is_used and assigned_user_id:
                configs_text += f"Назначен пользователю: {assigned_user_id}\n"
                if assigned_date:
                    try:
                        date = datetime.fromisoformat(assigned_date).strftime('%d.%m.%Y %H:%M')
                        configs_text += f"Дата назначения: {date}\n"
                    except:
                        pass
            
            configs_text += "\n"
    
    keyboard = get_configs_pagination_keyboard(page, total_pages, page_configs)
    
    if is_new:
        await message_or_callback.answer(configs_text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await message_or_callback.message.edit_text(configs_text, reply_markup=keyboard, parse_mode="HTML")
        await message_or_callback.answer()

# Обработчики команд
@router.message(CommandStart())
async def cmd_start(message: Message):
    user_id = message.from_user.id
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""
    
    add_user(user_id, username, first_name)
    user = get_user(user_id)
    has_config = user and user[4] is not None  # vpn_config
    
    welcome_text = f"""
👋 <b>Добро пожаловать, {first_name}!</b>

Этот бот поможет вам обойти ограничения белых списков на LTE и получить доступ к любым сайтам.

💰 <b>Тариф:</b> {SUBSCRIPTION_PRICE} рублей за {SUBSCRIPTION_DAYS} дней

🔐 <b>Как это работает:</b>
1. Вы оплачиваете подключение
2. Я вручную подключаю вас к VPN
3. Вы получаете конфиг и инструкцию
4. Наслаждаетесь свободным интернетом!

Выберите действие ниже:
"""
    
    await message.answer(welcome_text, reply_markup=get_main_keyboard(has_config), parse_mode="HTML")

@router.message(Command("help"))
async def cmd_help(message: Message):
    help_text = f"""
📖 <b>Помощь по боту</b>

<b>Основные команды:</b>
/start - Главное меню
/help - Справка

<b>Как подключиться:</b>
1. Нажмите "Подключить VPN"
2. Оплатите {SUBSCRIPTION_PRICE} рублей с ОБЯЗАТЕЛЬНЫМ комментарием (ваш ID)
3. Нажмите "Я оплатил"
4. Дождитесь подтверждения (обычно до 30 минут)
5. Получите конфиг и подключитесь

💰 <b>Тариф:</b> {SUBSCRIPTION_PRICE} рублей за {SUBSCRIPTION_DAYS} дней

❗️ <b>Важно:</b> 
• Обязательно указывайте комментарий при оплате!
• Каждый конфиг выдается только один раз
• Подписка активна {SUBSCRIPTION_DAYS} дней
• Для продления свяжитесь с @whiteburd

Если возникли проблемы - обратитесь в поддержку.
"""
    await message.answer(help_text, reply_markup=get_back_keyboard(), parse_mode="HTML")


# Обработчики callback
@router.callback_query(F.data == "back")
async def callback_back(callback: CallbackQuery):
    user = get_user(callback.from_user.id)
    has_config = user and user[4] is not None
    
    welcome_text = f"""
👋 <b>Главное меню</b>

Выберите действие:
"""
    await callback.message.edit_text(welcome_text, reply_markup=get_main_keyboard(has_config), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data.in_({"request_vpn", "renew_subscription"}))
async def process_vpn_request(callback: CallbackQuery):
    # Если пользователь хочет купить новую подписку, сначала покажем подтверждение
    if callback.data == "renew_subscription":
        confirm_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да, заменить", callback_data="confirm_renew")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="back")]
        ])
        await callback.message.edit_text(
            "⚠️ <b>Подтверждение</b>\n\n"
            "Вы собираетесь приобрести новую подписку. Это действие заменит ваш текущий VPN-конфиг и сбросит срок его действия.\n\n"
            "Вы уверены, что хотите продолжить?",
            reply_markup=confirm_keyboard,
            parse_mode="HTML"
        )
        await callback.answer()
        return

    # --- Остальная логика для новых пользователей остается без изменений ---
    user_id = callback.from_user.id
    user = get_user(user_id)

    if not user:
        add_user(user_id, callback.from_user.username or "", callback.from_user.first_name or "")
        user = get_user(user_id)

    status = user[5] if user else "new"

    if status == "active":
        days_left = get_subscription_days_left(user_id)
        if days_left == 0:
            await callback.answer("⏰ Ваша подписка истекла! Нажмите 'Купить новую подписку'", show_alert=True)
            conn = sqlite3.connect('vpn_bot.db')
            cursor = conn.cursor()
            cursor.execute('UPDATE users SET status = "expired", vpn_config = NULL, subscription_end = NULL WHERE user_id = ?', (user_id,))
            conn.commit()
            conn.close()
        else:
            await callback.answer("✅ У вас уже есть активный VPN!", show_alert=True)
        return

    if status in ["pending", "payment_confirmed"]:
        await callback.answer("⏳ Ваша предыдущая заявка еще в обработке", show_alert=True)
        return
    
    # Эта часть теперь выполняется только для новых пользователей (request_vpn)
    payment_text = f"""
💳 <b>Оплата подключения к VPN</b>

<b>Реквизиты для оплаты:</b>
{PAYMENT_LINK}

❗️ <b>ОБЯЗАТЕЛЬНО укажите комментарий:</b>
<code>{user_id}</code>

💰 <b>Стоимость:</b> {SUBSCRIPTION_PRICE} рублей/месяц

<b>Как оплатить:</b>
1. Перейдите по ссылке выше
2. Введите сумму
3. В комментарии укажите: <code>{user_id}</code>
4. Оплатите
5. Вернитесь сюда и нажмите "Я оплатил"

⏱ <b>После оплаты:</b>
Обычно подключение занимает до 30 минут. Вы получите уведомление, когда конфиг будет готов.
"""
    await callback.message.edit_text(payment_text, reply_markup=get_payment_keyboard(), parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()

@router.callback_query(F.data == "confirm_renew")
async def process_renew_confirmation(callback: CallbackQuery):
    """Показывает экран оплаты после подтверждения."""
    user_id = callback.from_user.id
    payment_text = f"""
💳 <b>Оплата новой подписки</b>

<b>Реквизиты для оплаты:</b>
{PAYMENT_LINK}

❗️ <b>ОБЯЗАТЕЛЬНО укажите комментарий:</b>
<code>{user_id}</code>

💰 <b>Стоимость:</b> {SUBSCRIPTION_PRICE} рублей/месяц

<b>Как оплатить:</b>
1. Перейдите по ссылке выше
2. Введите сумму
3. В комментарии укажите: <code>{user_id}</code>
4. Оплатите
5. Вернитесь сюда и нажмите "Я оплатил"

⏱ <b>После оплаты:</b>
Администратор проверит платеж и заменит ваш старый конфиг на новый.
"""
    await callback.message.edit_text(payment_text, reply_markup=get_payment_keyboard(), parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()

@router.callback_query(F.data == "paid")
async def callback_paid(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    
    if not user:
        await callback.answer("❌ Ошибка: пользователь не найден", show_alert=True)
        return
    
    status = user[5]
    
    # Блок проверки "if status == 'active':" был удален для поддержки покупки новой подписки
    
    if status == "payment_confirmed":
        await callback.answer("⏳ Оплата уже подтверждена, ожидайте конфиг", show_alert=True)
        return
    
    # Создаем заявку и обновляем статус
    add_request(user_id)
    update_user_status(user_id, "pending")
    set_payment_confirmed(user_id)
    
    # Уведомляем админа
    if ADMIN_ID and ADMIN_ID > 0:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"""
💰 <b>Пользователь сообщил об оплате</b>\n\n
Пользователь: {callback.from_user.first_name}\n
Username: @{callback.from_user.username or 'нет'}\n
ID: <code>{user_id}</code>\n
Комментарий для проверки: <code>{user_id}</code>\n\n
Выдайте конфиг: /give {user_id}\n
Отклонить: /reject {user_id}
""",
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Не удалось отправить уведомление админу: {e}")
    
    await callback.message.edit_text(
        "✅ <b>Спасибо!</b>\n\n"
        "Я получил информацию об оплате.\n"
        f"Администратор проверит платеж и подключит вас к VPN.\n\n"
        "⏱ Обычно это занимает до 30 минут.\n"
        "Вы получите уведомление, когда конфиг будет готов.",
        reply_markup=get_back_keyboard(),
        parse_mode="HTML"
    )
    await callback.answer("✅ Информация отправлена админу!")

@router.callback_query(F.data == "my_config")
async def callback_my_config(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    
    if not user or not user[4]:  # vpn_config
        await callback.answer("❌ Конфиг не найден. Оплатите подписку.", show_alert=True)
        return
    
    # Проверяем истечение подписки
    days_left = get_subscription_days_left(user_id)
    if days_left == 0:
        await callback.answer("⏰ Ваша подписка истекла! Оплатите продление.", show_alert=True)
        return
    
    days_left = get_subscription_days_left(user_id)
    days_text = f"\n⏰ <b>Осталось дней:</b> {days_left}" if days_left is not None else ""
    
    config_text = f"""
🔑 <b>Ваш VPN конфиг:</b>

<code>{user[4]}</code>
{days_text}

📋 <b>Как использовать:</b>
1. Скопируйте конфиг выше (нажмите на него)
2. Откройте приложение <b>HAPP</b> на телефоне
3. Добавьте конфиг (кнопка "+")
4. Подключитесь

📱 VPN работает только на мобильном интернете!
Нужна инструкция? Нажмите "Инструкция" в главном меню.
"""
    
    await callback.message.edit_text(config_text, reply_markup=get_back_keyboard(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "my_subscription")
async def callback_my_subscription(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    
    if not user or not user[4]:  # vpn_config
        await callback.answer("❌ У вас нет активной подписки. Оплатите подключение.", show_alert=True)
        return
    
    days_left = get_subscription_days_left(user_id)
    
    if days_left is None:
        subscription_text = """
📊 <b>Моя подписка</b>

❌ Не удалось получить информацию о подписке.
Обратитесь в поддержку.
"""
    elif days_left == 0:
        subscription_text = f"""
📊 <b>Моя подписка</b>

⚠️ <b>Подписка истекла!</b>

Для продления подписки свяжитесь с администратором @whiteburd

💰 <b>Стоимость продления:</b> {SUBSCRIPTION_PRICE} рублей/месяц
"""
    else:
        try:
            sub_end = datetime.fromisoformat(user[9])
            end_date = sub_end.strftime('%d.%m.%Y')
            
            subscription_text = f"""
📊 <b>Моя подписка</b>

✅ <b>Статус:</b> Активна
⏰ <b>Осталось дней:</b> {days_left}
📅 <b>Действует до:</b> {end_date}

💰 <b>Стоимость:</b> {SUBSCRIPTION_PRICE} рублей/месяц

💡 Для продления подписки свяжитесь с @whiteburd
"""
        except:
            subscription_text = f"""
📊 <b>Моя подписка</b>

✅ <b>Статус:</b> Активна
⏰ <b>Осталось дней:</b> {days_left}

💰 <b>Стоимость:</b> {SUBSCRIPTION_PRICE} рублей/месяц
"""
    
    await callback.message.edit_text(subscription_text, reply_markup=get_back_keyboard(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "instructions")
async def callback_instructions(callback: CallbackQuery):
    instructions_text = """
📱 <b>Инструкция по подключению</b>

👉 <b>VPN работает только на мобильных устройствах!</b>

Выберите вашу платформу:
"""
    await callback.message.edit_text(instructions_text, reply_markup=get_platform_keyboard(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "platform_android")
async def callback_platform_android(callback: CallbackQuery):
    android_text = """
📱 <b>Инструкция для Android</b>

<b>1. Установка приложения HAPP:</b>
• Откройте <b>Google Play Market</b>
• Найдите приложение <b>"HAPP"</b>
• Установите приложение

<b>2. Подключение:</b>
• Получите VPN конфиг в боте ("Мой конфиг")
• Скопируйте конфиг
• Откройте приложение <b>HAPP</b>
• Добавьте конфиг (кнопка "+")
• Вставьте скопированный конфиг
• Нажмите "Подключиться"

<b>3. Готово!</b>
• Убедитесь, что VPN подключен
• Теперь вы можете пользоваться интернетом без ограничений

💡 <b>Важно:</b> VPN работает только на мобильном интернете!

⚠️ <b>Внимание:</b> При первом подключении разрешите VPN - это безопасно!
"""
    await callback.message.edit_text(android_text, reply_markup=get_back_keyboard(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "platform_ios")
async def callback_platform_ios(callback: CallbackQuery):
    ios_text = """
🍎 <b>Инструкция для iOS</b>

<b>1. Установка приложения HAPP:</b>
• Откройте <b>App Store</b>
• Найдите приложение <b>"HAPP"</b>
• Установите приложение

<b>2. Подключение:</b>
• Получите VPN конфиг в боте ("Мой конфиг")
• Скопируйте конфиг
• Откройте приложение <b>HAPP</b>
• Добавьте конфиг (кнопка "+")
• Вставьте скопированный конфиг
• Разрешите добавление VPN конфигурации
• Нажмите "Подключиться"

<b>3. Готово!</b>
• Проверьте значок VPN в статус-баре
• Теперь вы можете пользоваться интернетом без ограничений

💡 <b>Важно:</b> VPN работает только на мобильном интернете!

⚠️ <b>Внимание:</b> iOS требует подтверждения для VPN - это безопасно, нажмите "Разрешить".
"""
    await callback.message.edit_text(ios_text, reply_markup=get_back_keyboard(), parse_mode="HTML")
    await callback.answer()

@router.callback_query(F.data == "support")
async def callback_support(callback: CallbackQuery, state: FSMContext):
    support_text = f"""
💬 <b>Поддержка</b>

Есть вопросы или проблемы? Мы поможем!

<b>Частые проблемы:</b>
• <b>Не подключается</b> - проверьте интернет и правильность конфига
• <b>Медленная скорость</b> - попробуйте переподключиться
• <b>Конфиг не работает</b> - напишите в поддержку

<b>Свяжитесь с нами:</b>
Напишите ваш вопрос в личку канала @whiteburd
"""
    await callback.message.edit_text(support_text, reply_markup=get_back_keyboard(), parse_mode="HTML")
    await state.set_state(UserStates.waiting_for_support_message)
    await callback.answer()

@router.message(UserStates.waiting_for_support_message)
async def process_support_message(message: Message, state: FSMContext):
    # Отправляем сообщение админу
    if ADMIN_ID and ADMIN_ID > 0:
        try:
            await bot.send_message(
            ADMIN_ID,
            f"💬 <b>Новое сообщение в поддержку</b>\n\n"
            f"От: {message.from_user.first_name} (@{message.from_user.username})\n"
            f"ID: {message.from_user.id}\n\n"
            f"Сообщение:\n{message.text}",
            parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Не удалось отправить сообщение поддержки админу: {e}")
    
    await message.answer(
        "✅ Ваше сообщение отправлено в поддержку!\n"
        "Мы ответим вам в ближайшее время.",
        reply_markup=get_back_keyboard()
    )
    await state.clear()

# Админские команды
@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    all_users = get_all_users()
    pending = get_pending_requests()
    free_configs, used_configs = get_config_stats()
    
    admin_text = f"""
👨‍💼 <b>Админ панель</b>

📊 <b>Статистика:</b>
• Всего пользователей: {len(all_users)}
• Активных: {sum(1 for u in all_users if u[5] == 'active')}
• Ожидают подключения: {len(pending)}

📦 <b>Пул конфигов:</b>
• Свободных: {free_configs}
• Использованных: {used_configs}

<b>Команды:</b>
/admin - Эта панель
/users - Список пользователей
/requests - Заявки на подключение
/addconfig - Добавить конфиг в пул
/configs - Статистика конфигов
/listconfigs - Просмотр и управление конфигами
/give [ID] - Выдать конфиг пользователю
/reject [ID] - Отклонить заявку
"""
    await message.answer(admin_text, parse_mode="HTML")

@router.message(Command("users"))
async def cmd_users(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    # Показываем первую страницу со всеми пользователями
    await show_users_page(message, page=0, filter_type='all', is_new=True)

@router.message(Command("requests"))
async def cmd_requests(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    pending = get_pending_requests()
    free_configs, _ = get_config_stats()
    
    if not pending:
        await message.answer("📭 Нет активных заявок")
        return
    
    requests_text = f"📋 <b>Активные заявки:</b>\n\n"
    requests_text += f"📦 Свободных конфигов: {free_configs}\n\n"
    
    for req in pending:
        user_id, username, first_name, status, request_time = req
        status_text = "💰 Оплачен" if status == "payment_confirmed" else "⏳ Ожидает оплаты"
        requests_text += f"{status_text}\n"
        requests_text += f"• {first_name} (@{username or 'нет'})\n"
        requests_text += f"• ID: <code>{user_id}</code>\n"
        requests_text += f"• Комментарий: <code>{user_id}</code>\n"
        requests_text += f"• Выдать конфиг: /give {user_id}\n\n"
    
    await message.answer(requests_text, parse_mode="HTML")

@router.message(Command("addconfig"))
async def cmd_addconfig(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    await state.set_state(AdminStates.waiting_for_config)
    await message.answer(
        "📤 <b>Добавление конфига в пул</b>\n\n"
        "Отправьте конфиг следующим сообщением.\n"
        "Вы можете отправлять конфиги один за другим.\n\n"
        "Для завершения напишите: /done",
        parse_mode="HTML"
    )

@router.message(AdminStates.waiting_for_config)
async def process_config_upload(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await state.clear()
        return
    
    if message.text == "/done":
        await state.clear()
        free_configs, used_configs = get_config_stats()
        await message.answer(
            f"✅ <b>Загрузка завершена!</b>\n\n"
            f"📦 Текущая статистика:\n"
            f"• Свободных: {free_configs}\n"
            f"• Использованных: {used_configs}",
            parse_mode="HTML"
        )
        return
    
    config = message.text.strip()
    
    # Добавляем конфиг в пул
    add_config_to_pool(config)
    
    free_configs, _ = get_config_stats()
    await message.answer(
        f"✅ Конфиг добавлен в пул!\n\n"
        f"📦 Всего свободных конфигов: {free_configs}\n\n"
        f"Отправьте еще один конфиг или /done для завершения.",
        parse_mode="HTML"
    )

@router.message(Command("configs"))
async def cmd_configs(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    free_configs, used_configs = get_config_stats()
    total = free_configs + used_configs
    
    configs_text = f"""
📦 <b>Статистика конфигов</b>

• Всего конфигов: {total}
• Свободных: {free_configs}
• Использованных: {used_configs}

<b>Команды:</b>
/addconfig - Добавить конфиг в пул
/listconfigs - Просмотр и управление конфигами
"""
    
    await message.answer(configs_text, parse_mode="HTML")

@router.message(Command("listconfigs"))
async def cmd_listconfigs(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    # Показываем первую страницу с конфигами
    await show_configs_page(message, page=0, is_new=True)

# Обработчики пагинации пользователей
@router.callback_query(F.data.startswith("users_page_"))
async def callback_users_page(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔️ У вас нет доступа", show_alert=True)
        return
    
    # Парсим данные: users_page_{filter_type}_{page}
    # filter_type может содержать underscore (например, with_sub)
    data = callback.data.replace("users_page_", "", 1)
    parts = data.rsplit("_", 1)  # Разделяем с конца только последний underscore
    
    if len(parts) == 2:
        filter_type = parts[0]
        page = int(parts[1])
        await show_users_page(callback, page=page, filter_type=filter_type, is_new=False)
    else:
        await callback.answer()

@router.callback_query(F.data.startswith("users_filter_"))
async def callback_users_filter(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔️ У вас нет доступа", show_alert=True)
        return
    
    # Парсим данные: users_filter_{filter_type}_{page}
    # filter_type может содержать underscore (например, with_sub)
    data = callback.data.replace("users_filter_", "", 1)
    parts = data.rsplit("_", 1)  # Разделяем с конца только последний underscore
    
    if len(parts) == 2:
        filter_type = parts[0]
        page = int(parts[1])
        await show_users_page(callback, page=page, filter_type=filter_type, is_new=False)
    else:
        await callback.answer()

@router.callback_query(F.data == "users_page_info")
async def callback_users_page_info(callback: CallbackQuery):
    await callback.answer()

# Обработчики пагинации конфигов
@router.callback_query(F.data.startswith("configs_page_"))
async def callback_configs_page(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔️ У вас нет доступа", show_alert=True)
        return
    
    # Парсим данные: configs_page_{page}
    data = callback.data.replace("configs_page_", "", 1)
    
    try:
        page = int(data)
        await show_configs_page(callback, page=page, is_new=False)
    except ValueError:
        await callback.answer()

@router.callback_query(F.data == "configs_page_info")
async def callback_configs_page_info(callback: CallbackQuery):
    await callback.answer()

@router.callback_query(F.data.startswith("delconfig_"))
async def callback_delete_config(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔️ У вас нет доступа", show_alert=True)
        return
    
    # Парсим данные: delconfig_{config_id}_{page}
    data = callback.data.replace("delconfig_", "", 1)
    parts = data.rsplit("_", 1)
    
    if len(parts) == 2:
        try:
            config_id = int(parts[0])
            page = int(parts[1])
            
            # Удаляем конфиг и получаем результат
            success, user_id_to_notify = delete_config(config_id)
            
            if success:
                await callback.answer("✅ Конфиг удален!", show_alert=True)
                
                # Если был пользователь для уведомления, отправляем ему сообщение
                if user_id_to_notify:
                    try:
                        await bot.send_message(
                            user_id_to_notify,
                            "❗️ <b>Ваша подписка была деактивирована администратором.</b>\n\n"
                            "Ваш VPN-конфиг был удален.\n\n"
                            "Если вы считаете, что это произошло по ошибке, или хотите уточнить детали, "
                            "пожалуйста, свяжитесь с поддержкой: @whiteburd",
                            parse_mode="HTML"
                        )
                        logger.info(f"Пользователь {user_id_to_notify} был уведомлен о деактивации.")
                    except Exception as e:
                        logger.error(f"Не удалось уведомить пользователя {user_id_to_notify} о деактивации: {e}")
                        await callback.answer("Не удалось уведомить пользователя.", show_alert=True)

                # Обновляем страницу со списком конфигов
                await show_configs_page(callback, page=page, is_new=False)
            else:
                await callback.answer("❌ Конфиг не найден", show_alert=True)
        except ValueError:
            await callback.answer("❌ Ошибка при удалении", show_alert=True)
    else:
        await callback.answer()

@router.message(Command("reject"))
async def cmd_reject(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    try:
        parts = message.text.split()
        if len(parts) < 2:
            await message.answer("❌ Использование: /reject [ID пользователя]\n\nНапример: /reject 123456789")
            return
        
        target_user_id = int(parts[1])
        user = get_user(target_user_id)
        
        if not user:
            await message.answer(f"❌ Пользователь с ID {target_user_id} не найден")
            return
        
        # Отклоняем заявку
        reject_request(target_user_id)
        
        # Уведомляем пользователя
        try:
            await bot.send_message(
                target_user_id,
                f"❌ <b>Ваша заявка отклонена</b>\n\n"
                f"К сожалению, ваша заявка на VPN была отклонена.\n\n"
                f"Возможные причины:\n"
                f"• Не подтверждена оплата\n"
                f"• Неверный комментарий при оплате\n"
                f"• Другие технические причины\n\n"
                f"Для уточнения деталей свяжитесь с @whiteburd\n\n"
                f"Вы можете оформить новую заявку через /start",
                parse_mode="HTML"
            )
            
            await message.answer(
                f"✅ <b>Заявка отклонена</b>\n\n"
                f"Пользователь: {user[2]}\n"
                f"ID: {target_user_id}\n\n"
                f"Пользователь уведомлен об отклонении.",
                parse_mode="HTML"
            )
        except Exception as e:
            await message.answer(
                f"✅ Заявка отклонена, но не удалось уведомить пользователя.\n"
                f"Ошибка: {str(e)}",
                parse_mode="HTML"
            )
    except (ValueError, IndexError):
        await message.answer("❌ Неверный формат. Использование: /reject [ID пользователя]")

@router.message(Command("give"))
async def cmd_give(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔️ У вас нет доступа к этой команде.")
        return
    
    try:
        parts = message.text.split()
        if len(parts) < 2:
            await message.answer("❌ Использование: /give [ID пользователя]\n\nНапример: /give 123456789")
            return
        
        target_user_id = int(parts[1])
        user = get_user(target_user_id)
        
        if not user:
            await message.answer(f"❌ Пользователь с ID {target_user_id} не найден")
            return
        
        # Определяем, является ли это покупкой новой подписки (вместо первой)
        is_renewal = bool(user[4])  # user[4] это vpn_config
        
        if is_renewal:
            logger.info(f"Выдача нового конфига пользователю {target_user_id}. Старый конфиг будет заменен.")
        
        # Выдаем конфиг из пула
        config_text = assign_free_config_to_user(target_user_id)
        
        if not config_text:
            await message.answer(
                "❌ <b>Нет свободных конфигов!</b>\n\n"
                "Добавьте конфиги в пул: /addconfig",
                parse_mode="HTML"
            )
            return
        
        # Уведомляем пользователя
        try:
            # Формируем заголовок уведомления на основе типа операции
            notification_title = "🎉 Ваша новая подписка готова!" if is_renewal else "🎉 Ваш VPN готов!"
            
            await bot.send_message(
                target_user_id,
                f"<b>{notification_title}</b>\n\n"
                f"Ваш новый конфиг успешно активирован. Теперь вы можете подключиться к VPN.\n\n"
                f"📊 <b>Срок действия:</b> {SUBSCRIPTION_DAYS} дней\n"
                f"💰 <b>Стоимость:</b> {SUBSCRIPTION_PRICE} рублей\n\n"
                f"Нажмите /start и выберите \"Мой конфиг\", чтобы получить новый ключ.",
                parse_mode="HTML"
            )
            
            free_configs, _ = get_config_stats()
            await message.answer(
                f"✅ <b>Конфиг выдан успешно!</b>\n\n"
                f"Пользователь: {user[2]}\n"
                f"ID: {target_user_id}\n"
                f"Статус: active\n\n"
                f"📦 Осталось свободных конфигов: {free_configs}",
                parse_mode="HTML"
            )
        except Exception as e:
            await message.answer(
                f"⚠️ Конфиг выдан, но не удалось уведомить пользователя.\n"
                f"Ошибка: {str(e)}",
                parse_mode="HTML"
            )
    except (ValueError, IndexError):
        await message.answer("❌ Неверный формат. Использование: /give [ID пользователя]")

# Главная функция
async def main():
    init_db()
    
    # Инициализация и запуск планировщика для периодической проверки истекших подписок
    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
    scheduler.add_job(check_and_expire_subscriptions, 'interval', hours=6)
    scheduler.start()
    logger.info("Планировщик задач запущен. Проверка подписок каждые 6 часов.")
    
    logger.info("Запуск бота...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
